"""Periodic full-tree sweeper that recovers inotify/FSEvents drop events (IF-0-P14-5)."""

import hashlib
import io
import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Collection, Dict, Iterable, List, Optional, Tuple

from ..core.ignore_patterns import build_walker_filter
from ..health.repository_readiness import RepositoryReadinessState
from ..indexing.admission import index_admission_reason
from ..indexing.lock_registry import WriterWaitCancelled, lock_registry
from ..metrics.prometheus_exporter import mcp_watcher_sweep_errors_total
from ..plugins.language_registry import get_all_extensions, get_language_by_extension
from ..storage.sqlite_store import SQLiteStore

logger = logging.getLogger(__name__)

_CODE_EXTENSIONS = get_all_extensions()

ENV_SWEEP_MINUTES: str = "MCP_WATCHER_SWEEP_MINUTES"
DEFAULT_SWEEP_MINUTES: int = 60

#: ``(repo_id, path, repo_root, is_excluded, size_bytes) -> reason or None``.
#: ``None`` means the indexer stores the file. Production wiring passes
#: ``EnhancedDispatcher.index_admission_reason`` so the sweep and the indexer
#: share one predicate (Consiliency/Code-Index-MCP#114).
AdmissionReason = Callable[[str, Path, Path, Callable[[Path], bool], Optional[int]], Optional[str]]

_DRIFT_LOG_SAMPLE = 5
#: Upper bound on sweeps skipped between retries of a failing reconciliation
#: (backoff doubles from zero: retry next sweep, then skip 1, 3, 7, then 15).
_MAX_DRIFT_RETRY_SKIPS = 15
#: Least time between two requested rescans of one repository, and the first
#: retry delay while it cannot be compared. The delay doubles up to the interval.
RESCAN_COOLDOWN_SECONDS = 30.0

#: Sync outcomes after which the index matches the commit.
SYNCED_ACTIONS = frozenset({"full_index", "incremental_update", "up_to_date", "downloaded"})
#: Refusals that pass on their own: Git or the index could not be read just then.
_TEMPORARY_REFUSALS = frozenset(
    {
        RepositoryReadinessState.UNREGISTERED_REPOSITORY.value,
        RepositoryReadinessState.INDEX_LOCKED.value,
    }
)


def sync_needs_retry(result: Any) -> bool:
    """Whether a sync failed for now. Refusing uncommitted edits is a normal answer."""
    return result.action == "failed" or (
        result.action == "refused" and getattr(result, "code", None) in _TEMPORARY_REFUSALS
    )


def _default_admission_reason(
    _repo_id: str,
    path: Path,
    root: Path,
    is_excluded: Callable[[Path], bool],
    size_bytes: Optional[int],
) -> Optional[str]:
    return index_admission_reason(path, root, is_excluded, size_bytes)


class WatcherSweeper:
    """Periodically diffs filesystem vs SQLite to recover missed watchdog events.

    Calls on_missed_path(repo_id, relative_path) for each code file present on disk
    but absent from the SQLite index. The caller is responsible for re-indexing the file.

    The filesystem side is exactly the set of files the indexer would store, as
    decided by the shared admission predicate. Drift that survives the
    reconciliation it triggered is not acted on again until the tree or the
    drift itself changes, so an unfixable difference cannot cause a rebuild on
    every interval.

    ``request_rescan`` wakes the same thread early for one repository, for a
    watcher that discarded events or whose sync failed. The request stays open
    until that repository has been compared and its drift reconciled. An index
    whose build failed goes to ``recover_failed(repo_id)`` instead, since every
    sync of it is a full rebuild (Consiliency/Code-Index-MCP#145). That returns
    None if the index is usable, True to close the request and False to be
    asked again. A full sweep repairs such an index only if a stored row
    differs from the tree.

    ``on_rows_current(repo_id, commit)`` is told which commit the rows match
    when nothing is left to repair, and returns False to be asked again.

    Thread model: single daemon thread using Event.wait() for clean stop.
    """

    def __init__(
        self,
        on_missed_path: Optional[Callable[[str, str], None]],
        repo_roots_provider: Callable[[], Dict[str, Path]],
        store: Optional[SQLiteStore],
        on_missed_create: Optional[Callable[[str, str], None]] = None,
        on_missed_delete: Optional[Callable[[str, str], None]] = None,
        on_missed_rename: Optional[Callable[[str, str, str], None]] = None,
        store_provider: Optional[Callable[[str], SQLiteStore]] = None,
        interval_minutes: int = DEFAULT_SWEEP_MINUTES,
        clock: Callable[[], float] = time.monotonic,
        on_repository_drift: Optional[Callable[[str], None]] = None,
        admission_reason: Optional[AdmissionReason] = None,
        on_rows_current: Optional[Callable[[str, str], bool]] = None,
        recover_failed: Optional[Callable[[str], Optional[bool]]] = None,
    ) -> None:
        self._on_missed_create = on_missed_create or on_missed_path or (lambda _r, _p: None)
        self._on_missed_delete = on_missed_delete or (lambda _r, _p: None)
        self._on_missed_rename = on_missed_rename or (lambda _r, _o, _n: None)
        self._repo_roots_provider = repo_roots_provider
        self._store = store
        self._store_provider = store_provider
        self._clock = clock
        self._on_repository_drift = on_repository_drift
        self._on_rows_current = on_rows_current
        self._recover_failed = recover_failed
        self._admission_reason: AdmissionReason = admission_reason or _default_admission_reason
        # repo_id -> signature of the drift the sweep last acted on.
        self._acted_drift: Dict[str, str] = {}
        # repo_id -> signature already logged as suppressed (log once).
        self._suppressed_drift_logged: Dict[str, str] = {}
        # repo_id -> (signature, consecutive failures, sweeps left to skip).
        self._failed_drift: Dict[str, Tuple[str, int, int]] = {}
        # repo_id -> the drift handed to the current on_repository_drift call.
        self._current_drift: Dict[str, Dict[str, Any]] = {}

        # Env var overrides constructor arg when set
        env_val = os.environ.get(ENV_SWEEP_MINUTES)
        if env_val is not None:
            try:
                interval_minutes = int(env_val)
            except ValueError:
                pass

        self.interval_minutes = interval_minutes
        self._stop_event = threading.Event()
        # Set by a rescan request or by stop; ends the loop's wait early.
        self._wake = threading.Event()
        self._rescan_lock = threading.Lock()
        # repo_id -> (due time, delay before the next retry).
        self._rescans: Dict[str, Tuple[float, float]] = {}
        # repo_id -> when its last requested rescan began, then when it ended.
        self._last_rescan: Dict[str, float] = {}
        # Repositories the current sweep compared and left without open drift.
        self._settled: set[str] = set()
        self._thread: threading.Thread = None  # type: ignore[assignment]

    def start(self) -> None:
        """Start the background sweep thread."""
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="watcher-sweeper")
        self._thread.start()

    def stop(self) -> None:
        """Stop and drain the sweep owner before its storage can be released."""
        self._stop_event.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()

    def stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def request_rescan(self, repo_id: str) -> None:
        """Ask the sweep thread to compare one repository soon; returns at once.

        Requests made while one is open, or within the cooldown, collapse into
        a single rescan. A request never shortens the wait of an open one, so
        sustained overflow cannot defeat the retry backoff.
        """
        with self._rescan_lock:
            if repo_id in self._rescans:
                return
            due = self._clock()
            if repo_id in self._last_rescan:
                due = max(due, self._last_rescan[repo_id] + RESCAN_COOLDOWN_SECONDS)
            self._rescans[repo_id] = (due, RESCAN_COOLDOWN_SECONDS)
        self._wake.set()

    def _loop(self) -> None:
        # A repair that waits for another writer must not begin after stop.
        with lock_registry.waits_end_with(self._stop_event):
            self._sweep_until_stopped()

    def _sweep_until_stopped(self) -> None:
        """Daemon loop: sweep everything per interval, and single repositories on request."""
        next_sweep = self._clock() + self.interval_minutes * 60
        while not self._stop_event.is_set():
            with self._rescan_lock:
                due = min([next_sweep, *(due for due, _delay in self._rescans.values())])
            self._wake.wait(timeout=max(0.0, due - self._clock()))
            self._wake.clear()
            if self._stop_event.is_set():
                break
            now = self._clock()
            if now < next_sweep:
                self._run_due_rescans(now)
                continue
            try:
                self.sweep_once()
            except Exception as e:
                self._note_sweep_error(e)
            next_sweep = self._clock() + self.interval_minutes * 60

    @staticmethod
    def _note_sweep_error(error: Exception) -> None:
        if isinstance(error, WriterWaitCancelled):
            return  # Stopping called the repair off.
        logger.warning("watcher sweep error: %s", type(error).__name__)
        mcp_watcher_sweep_errors_total.inc()

    def _run_due_rescans(self, now: float) -> None:
        """Rescan each due repository on its own, so one that raises holds back no other."""
        with self._rescan_lock:
            requested = [repo_id for repo_id, (due, _delay) in self._rescans.items() if due <= now]
        for repo_id in requested:
            if self._stop_event.is_set():
                return
            self._run_rescan(repo_id)

    def _run_rescan(self, repo_id: str) -> None:
        with self._rescan_lock:
            # A request made from here on is a new one: it may concern changes
            # this rescan has already read past.
            _due, delay = self._rescans.pop(repo_id)
            self._last_rescan[repo_id] = self._clock()
        self._settled.discard(repo_id)
        failed = self._failed_drift.get(repo_id)
        if failed is not None:
            # This request has waited its own delay. The skips are for full
            # sweeps; applied here too, the two waits would multiply.
            self._failed_drift[repo_id] = (failed[0], failed[1], 0)
        try:
            recovered = self._recover_failed(repo_id) if self._recover_failed else None
            if recovered is None:
                self.sweep_once(frozenset({repo_id}))
            elif recovered:
                self._settled.add(repo_id)
        except Exception as e:
            self._note_sweep_error(e)
        limit = max(RESCAN_COOLDOWN_SECONDS, self.interval_minutes * 60)
        finished = self._clock()
        with self._rescan_lock:
            if repo_id not in self._settled:
                # A dirty, unavailable or failing repository has not recovered yet.
                # Replaces a request made meanwhile: the retry covers it too.
                self._rescans[repo_id] = (finished + delay, min(delay * 2, limit))
                logger.info(
                    "watcher sweep: rescan of %s is still open; next attempt in %.0f s",
                    repo_id,
                    delay,
                )
            elif repo_id in self._last_rescan:  # still registered
                # The cooldown runs from the end, or a slow comparison under
                # sustained overflow would repeat back to back.
                self._last_rescan[repo_id] = finished
                if repo_id in self._rescans:
                    self._rescans[repo_id] = (
                        finished + RESCAN_COOLDOWN_SECONDS,
                        RESCAN_COOLDOWN_SECONDS,
                    )

    def sweep_once(self, only: Optional[Collection[str]] = None) -> List[str]:
        """Diff filesystem vs SQLite; call on_missed_path for each absent file.

        ``only`` limits the sweep to those repositories.
        Returns list of repo_ids that had drift.
        """
        drifted: List[str] = []
        repos = self._repo_roots_provider()
        if only is not None:
            # An unregistered repository needs no recovery.
            for repo_id in set(only) - set(repos):
                self._settled.add(repo_id)
                with self._rescan_lock:
                    self._last_rescan.pop(repo_id, None)
            repos = {repo_id: root for repo_id, root in repos.items() if repo_id in only}
        elif len(repos) > 1:
            return self._sweep_each(list(repos))

        for repo_id, repo_root in repos.items():
            if self._stop_event.is_set():
                return drifted
            repo_root = Path(repo_root)
            if not repo_root.exists():
                continue
            store = self._store_provider(repo_id) if self._store_provider else self._store
            if store is None:
                continue

            # Resolve SQLite integer repo id
            repo_record = store.get_repository(str(repo_root))
            if repo_record is None:
                continue
            sqlite_repo_id: int = repo_record["id"]

            known_files = store.get_all_files(repository_id=sqlite_repo_id)
            known_by_path = {f["relative_path"]: f for f in known_files if f.get("relative_path")}

            gitignore_filter = build_walker_filter(repo_root)
            deferred_languages = self._deferred_languages(store)
            repo_has_drift = False
            tracked_blobs = None
            tree_digest = ""
            observed_commit: Optional[str] = None
            transformed_paths: set[str] = set()
            if (repo_root / ".git").exists():
                clean = subprocess.run(
                    ["git", "diff", "--quiet", "HEAD", "--"],
                    cwd=repo_root,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )
                if clean.returncode != 0:
                    continue
                tracked_blobs = {}
                # The drift is computed against exactly this commit; the
                # repair revalidates it under the repository lock (#145).
                observed_commit = (
                    subprocess.run(
                        ["git", "rev-parse", "--verify", "HEAD^{commit}"],
                        cwd=repo_root,
                        capture_output=True,
                        check=True,
                        timeout=30,
                    )
                    .stdout.decode("ascii")
                    .strip()
                )
                listing = subprocess.run(
                    ["git", "ls-tree", "-r", "-l", "-z", observed_commit],
                    cwd=repo_root,
                    capture_output=True,
                    check=True,
                    timeout=30,
                ).stdout
                tree_digest = hashlib.sha256(listing).hexdigest()
                for record in listing.split(b"\0"):
                    if not record:
                        continue
                    metadata, path = record.split(b"\t", 1)
                    mode, kind, oid, size = metadata.split()
                    if kind == b"blob" and mode in {b"100644", b"100755"}:
                        tracked_blobs[os.fsdecode(path)] = (oid.decode("ascii"), int(size))
                if tracked_blobs:
                    attributes = subprocess.run(
                        [
                            "git",
                            "check-attr",
                            "-z",
                            "--cached",
                            "--stdin",
                            "filter",
                            "ident",
                            "working-tree-encoding",
                        ],
                        cwd=repo_root,
                        input=b"\0".join(os.fsencode(path) for path in tracked_blobs) + b"\0",
                        capture_output=True,
                        check=True,
                        timeout=30,
                    ).stdout.split(b"\0")
                    for index in range(0, len(attributes) - 1, 3):
                        if attributes[index + 2] not in {b"unspecified", b"unset"}:
                            transformed_paths.add(os.fsdecode(attributes[index]))

            fs_by_path: Dict[str, str] = {}
            for directory, children, filenames in os.walk(repo_root, followlinks=False):
                if self._stop_event.is_set():
                    return drifted
                root = Path(directory)
                children[:] = [name for name in children if not gitignore_filter(root / name)]
                for name in filenames:
                    fs_path = root / name
                    relative = fs_path.relative_to(repo_root).as_posix()
                    blob = tracked_blobs.get(relative) if tracked_blobs is not None else None
                    if tracked_blobs is not None and blob is None:
                        continue
                    if (
                        deferred_languages
                        and get_language_by_extension(fs_path.suffix.lower()) in deferred_languages
                    ):
                        # The published generation left this language out
                        # because its grammar was unavailable: not drift. The
                        # sync/ref-poller repair indexes it once the grammar
                        # loads, without a full rebuild (#117 review).
                        continue
                    if self._admission_reason(
                        repo_id,
                        fs_path,
                        repo_root,
                        gitignore_filter,
                        blob[1] if blob else None,
                    ):
                        continue
                    if fs_path.is_file():
                        if blob is not None and relative in transformed_paths:
                            with tempfile.TemporaryFile() as committed:
                                subprocess.run(
                                    ["git", "cat-file", "blob", blob[0]],
                                    cwd=repo_root,
                                    stdout=committed,
                                    stderr=subprocess.PIPE,
                                    check=True,
                                    timeout=30,
                                )

                                def open_committed():
                                    committed.seek(0)
                                    return os.fdopen(os.dup(committed.fileno()), "rb")

                                fs_by_path[relative] = self._hash_stream(open_committed)
                        else:
                            fs_by_path[relative] = self._hash_file(fs_path)

            created = set(fs_by_path) - set(known_by_path)
            modified = {
                path
                for path in set(fs_by_path) & set(known_by_path)
                if fs_by_path[path]
                != (known_by_path[path].get("content_hash") or known_by_path[path].get("hash"))
            }
            retained = self._retained_paths(store, sqlite_repo_id)
            deleted = {
                rel
                for rel in set(known_by_path) - set(fs_by_path)
                if rel not in retained
                and self._indexed_path_should_report_delete(repo_root, rel, gitignore_filter)
            }
            renamed = self._match_renames(created, deleted, fs_by_path, known_by_path)
            renamed_created = {new for _old, new in renamed}
            renamed_deleted = {old for old, _new in renamed}

            if not (created or modified or deleted):
                self._acted_drift.pop(repo_id, None)
                self._suppressed_drift_logged.pop(repo_id, None)
                self._failed_drift.pop(repo_id, None)
                self._settle(repo_id, observed_commit)
                continue
            signature = self._drift_signature(
                tree_digest, created, modified, deleted, fs_by_path, known_by_path
            )
            if self._acted_drift.get(repo_id) == signature:
                self._log_suppressed_drift(repo_id, signature, created, modified, deleted)
                self._settle(repo_id, observed_commit)
                continue
            self._suppressed_drift_logged.pop(repo_id, None)
            if self._stop_event.is_set():
                return drifted

            if self._on_repository_drift is not None:
                failure = self._failed_drift.get(repo_id)
                if failure is not None and failure[0] == signature and failure[2] > 0:
                    self._failed_drift[repo_id] = (failure[0], failure[1], failure[2] - 1)
                    logger.debug("watcher sweep: reconcile retry for %s backed off", repo_id)
                    continue
                # Only a reconciliation that reports success (``True``) records
                # the signature. A failed or refused sync, or one that raised,
                # is retried with bounded backoff, never suppressed (#114 review).
                logger.info(
                    "watcher sweep: drift in %s (%d created, %d modified, %d deleted; "
                    "sample %s); reconciling",
                    repo_id,
                    len(created),
                    len(modified),
                    len(deleted),
                    sorted(created | modified | deleted)[:_DRIFT_LOG_SAMPLE],
                )
                index_path = getattr(store, "db_path", None)
                self._current_drift[repo_id] = {
                    "created": sorted(created),
                    "modified": sorted(modified),
                    "deleted": sorted(deleted),
                    # What the drift was computed against: the HEAD tree and
                    # the published generation the rows came from (#145).
                    "commit": observed_commit,
                    "index_path": str(index_path) if index_path else None,
                }
                try:
                    reconciled = self._on_repository_drift(repo_id) is True
                except Exception:
                    self._record_reconcile_failure(repo_id, signature)
                    raise
                finally:
                    self._current_drift.pop(repo_id, None)
                drifted.append(repo_id)
                if reconciled:
                    self._acted_drift[repo_id] = signature
                    self._failed_drift.pop(repo_id, None)
                    self._settled.add(repo_id)
                else:
                    self._record_reconcile_failure(repo_id, signature)
                continue

            for old_rel, new_rel in sorted(renamed):
                if self._stop_event.is_set():
                    return drifted
                self._on_missed_rename(repo_id, old_rel, new_rel)
                repo_has_drift = True

            for rel_str in sorted((created - renamed_created) | modified):
                if self._stop_event.is_set():
                    return drifted
                self._on_missed_create(repo_id, rel_str)
                repo_has_drift = True

            for rel_str in sorted(deleted - renamed_deleted):
                if self._stop_event.is_set():
                    return drifted
                self._on_missed_delete(repo_id, rel_str)
                repo_has_drift = True

            self._acted_drift[repo_id] = signature
            self._settled.add(repo_id)
            if repo_has_drift:
                drifted.append(repo_id)

        return drifted

    def _sweep_each(self, repo_ids: List[str]) -> List[str]:
        """Sweep every repository even if one raises; the last error is raised at the end."""
        drifted: List[str] = []
        failure: Optional[Exception] = None
        for repo_id in repo_ids:
            try:
                drifted.extend(self.sweep_once(frozenset({repo_id})))
            except Exception as exc:
                if failure is not None:
                    self._note_sweep_error(failure)
                failure = exc
        if failure is not None:
            raise failure
        return drifted

    def _settle(self, repo_id: str, commit: Optional[str]) -> None:
        """Close the comparison, unless its commit still has to be indexed."""
        if self._on_rows_current is not None and commit is not None:
            if self._stop_event.is_set() or not self._on_rows_current(repo_id, commit):
                return
        self._settled.add(repo_id)

    def current_drift(self, repo_id: str) -> Optional[Dict[str, Any]]:
        """Drift of the reconciliation now running for ``repo_id``.

        Holds the drifted paths plus the ``commit`` and ``index_path``
        (published generation) they were computed against. Available only
        inside the ``on_repository_drift`` callback, so the reconciler can
        repair exactly these paths after revalidating both (#145).
        """
        drift = self._current_drift.get(repo_id)
        if not drift:
            return None
        return {
            key: list(value) if isinstance(value, list) else value for key, value in drift.items()
        }

    @staticmethod
    def _deferred_languages(store: Any) -> frozenset:
        """Languages the published generation left out for missing grammars (#117)."""
        reader = getattr(store, "get_grammar_degradation", None)
        if not callable(reader):
            return frozenset()
        try:
            marker = reader()
        except Exception:  # noqa: BLE001 - an unreadable marker excludes nothing
            return frozenset()
        languages = marker.get("languages") if isinstance(marker, dict) else None
        return frozenset(languages) if isinstance(languages, dict) else frozenset()

    def _record_reconcile_failure(self, repo_id: str, signature: str) -> None:
        previous = self._failed_drift.get(repo_id)
        failures = previous[1] + 1 if previous is not None and previous[0] == signature else 1
        skips = min(2 ** (failures - 1) - 1, _MAX_DRIFT_RETRY_SKIPS)
        self._failed_drift[repo_id] = (signature, failures, skips)
        logger.warning(
            "watcher sweep: drift reconciliation for %s did not succeed (attempt %d); "
            "retrying after %d more sweep(s)",
            repo_id,
            failures,
            skips,
        )

    @staticmethod
    def _retained_paths(store: SQLiteStore, repository_id: int) -> set:
        """Paths a generation rebuild keeps by design; they are never delete drift."""
        getter = getattr(store, "get_retained_relative_paths", None)
        if not callable(getter):
            return set()
        try:
            return set(getter(repository_id))
        except Exception as exc:
            logger.debug("retained path lookup failed: %s", type(exc).__name__)
            return set()

    @staticmethod
    def _drift_signature(
        tree_digest: str,
        created: Iterable[str],
        modified: Iterable[str],
        deleted: Iterable[str],
        fs_by_path: Dict[str, str],
        known_by_path: Dict[str, Dict],
    ) -> str:
        """Identify one drift observation: the tree plus each drifted path's hashes."""

        def known_hash(rel: str) -> str:
            record = known_by_path.get(rel) or {}
            return str(record.get("content_hash") or record.get("hash") or "")

        digest = hashlib.sha256(tree_digest.encode("ascii"))
        for marker, paths in (("C", created), ("M", modified), ("D", deleted)):
            for rel in sorted(paths):
                line = f"{marker}\0{rel}\0{fs_by_path.get(rel, '')}\0{known_hash(rel)}\n"
                digest.update(line.encode("utf-8", "surrogateescape"))
        return digest.hexdigest()

    def _log_suppressed_drift(
        self,
        repo_id: str,
        signature: str,
        created: set,
        modified: set,
        deleted: set,
    ) -> None:
        if self._suppressed_drift_logged.get(repo_id) == signature:
            logger.debug("watcher sweep: identical drift for %s still suppressed", repo_id)
            return
        self._suppressed_drift_logged[repo_id] = signature
        sample = sorted(created | modified | deleted)[:_DRIFT_LOG_SAMPLE]
        logger.warning(
            "watcher sweep: drift for %s survived reconciliation (%d created, %d modified, "
            "%d deleted; sample %s); not reconciling identical drift again until the tree "
            "changes",
            repo_id,
            len(created),
            len(modified),
            len(deleted),
            sample,
        )

    def _hash_file(self, path: Path) -> str:
        return self._hash_stream(lambda: path.open("rb"))

    @staticmethod
    def _hash_content(data: bytes) -> str:
        return WatcherSweeper._hash_stream(lambda: io.BytesIO(data))

    @staticmethod
    def _hash_stream(open_source) -> str:
        def normalized_hash(encoding: str) -> str:
            digest = hashlib.sha256()
            with io.TextIOWrapper(open_source(), encoding=encoding, newline=None) as source:
                for chunk in iter(lambda: source.read(8192), ""):
                    digest.update(chunk.encode("utf-8"))
            return digest.hexdigest()

        try:
            return normalized_hash("utf-8")
        except UnicodeDecodeError:
            return normalized_hash("latin-1")

    def _indexed_path_should_report_delete(
        self, repo_root: Path, rel: str, gitignore_filter
    ) -> bool:
        """Whether an indexed row absent from the stored file set is drift.

        A row whose path repository policy now ignores or excludes is always
        drift: the full walk would not store that file, so the row is stale
        (for example a mislabeled generation that predates a .gitignore
        change, #145). Otherwise only rows of code files are reported.
        """
        path = repo_root / rel
        if gitignore_filter(path):
            return True
        return path.suffix in _CODE_EXTENSIONS

    def _match_renames(
        self,
        created: set[str],
        deleted: set[str],
        fs_by_path: Dict[str, str],
        known_by_path: Dict[str, Dict],
    ) -> List[tuple[str, str]]:
        created_by_hash: Dict[str, List[str]] = {}
        deleted_by_hash: Dict[str, List[str]] = {}

        for rel in created:
            content_hash = fs_by_path.get(rel)
            if content_hash:
                created_by_hash.setdefault(content_hash, []).append(rel)
        for rel in deleted:
            content_hash = known_by_path[rel].get("content_hash") or known_by_path[rel].get("hash")
            if content_hash:
                deleted_by_hash.setdefault(content_hash, []).append(rel)

        renames: List[tuple[str, str]] = []
        for content_hash, old_paths in deleted_by_hash.items():
            new_paths = created_by_hash.get(content_hash, [])
            if len(old_paths) == 1 and len(new_paths) == 1:
                renames.append((old_paths[0], new_paths[0]))
        return renames
