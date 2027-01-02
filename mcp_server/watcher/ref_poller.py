"""Tracked-ref poller: triggers incremental reindex on branch tip advance."""

import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

from ..config.index_config import skip_disabled_repository
from ..health.repository_readiness import RepositoryReadinessState
from ..indexing.lock_registry import WriterWaitCancelled, lock_registry

logger = logging.getLogger(__name__)

# Per-repo attachment state: "attached" | "detached"
# Keyed by repository_id.  Module-level to survive poller restarts, but the
# poller is single-writer per loop iteration so no lock is needed.
_FALLBACK_BRANCHES = ("main", "master", "HEAD")

#: Longest wait before a build that keeps failing is tried again.
MAX_RETRY_SECONDS = 1800.0

#: Waits before each automatic retry of unfinished semantic work of one commit.
#: After the last one a new commit, a manual sync or a restart has to follow.
SEMANTIC_RETRY_SECONDS = (300.0, 900.0, 3600.0, 14400.0, 43200.0)


class RefPoller:
    """Poll refs/heads/<tracked_branch> per repo and trigger reindex on advance."""

    def __init__(
        self,
        registry: Any,
        git_index_manager: Any,
        dispatcher: Any,
        repo_resolver: Any,
        *,
        interval_seconds: int = 30,
    ) -> None:
        self._registry = registry
        self._git_index_manager = git_index_manager
        self._repo_resolver = repo_resolver
        self._interval = interval_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        # "attached" | "detached" per repo_id; unknown treated as "attached"
        self._last_branch_state: Dict[str, str] = {}
        # repo_id -> (registration and tip that failed to build, failures, next try)
        self._failed_builds: Dict[str, Tuple[Tuple[str, str], int, float]] = {}
        # repo_id -> (registration and tip lacking semantics, retries, next retry)
        self._semantic_retries: Dict[str, Tuple[Tuple[str, str], int, float]] = {}

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="RefPoller")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join()

    def _run(self) -> None:
        # Stopping must not wait out another process's build.
        with lock_registry.waits_end_with(self._stop_event):
            self._poll_until_stopped()

    def _poll_until_stopped(self) -> None:
        while not self._stop_event.is_set():
            for repo in self._registry.list_all():
                if self._stop_event.is_set():
                    return
                try:
                    self._poll_one(repo)
                except WriterWaitCancelled:
                    return
                except Exception as exc:
                    logger.error(
                        "Unhandled error polling repo %s (%s)",
                        getattr(repo, "repository_id", "unknown"),
                        type(exc).__name__,
                    )
            self._stop_event.wait(self._interval)

    def _poll_one(self, repo_info: Any) -> None:
        if not getattr(repo_info, "auto_sync", True) or not getattr(repo_info, "active", True):
            return
        tracked_branch = getattr(repo_info, "tracked_branch", None)
        if not tracked_branch:
            return

        repo_id = repo_info.repository_id
        owner = getattr(repo_info, "registration_id", None)
        if not owner:
            logger.warning("ref_poller: skipping unbound registration for %s", repo_id)
            return
        repo_path = Path(repo_info.path)
        if skip_disabled_repository(repo_path):
            return
        if self._is_unsupported_worktree(repo_path):
            logger.warning("ref_poller: unsupported worktree for %s; skipping", repo_id)
            return

        current_branch = self._current_branch(repo_path)
        if current_branch is not None and current_branch != tracked_branch:
            if self._read_ref(repo_path, tracked_branch) is None:
                logger.warning(
                    "ref_poller: tracked ref %s missing for %s; skipping",
                    tracked_branch,
                    repo_id,
                )
            else:
                logger.info(
                    "ref_poller: skipping %s because current branch %r != tracked branch %r",
                    repo_id,
                    current_branch,
                    tracked_branch,
                )
            self._last_branch_state[repo_id] = "attached"
            return

        if current_branch != tracked_branch:
            self._last_branch_state[repo_id] = "detached" if current_branch is None else "attached"
            logger.info(
                "ref_poller: skipping %s because current branch %r != tracked branch %r",
                repo_id,
                current_branch,
                tracked_branch,
            )
            return

        tip_sha = self._read_ref(repo_path, tracked_branch)

        # --- Detached HEAD / branch-rename detection ---
        if tip_sha is None:
            self._last_branch_state[repo_id] = "detached"
            logger.warning(
                "ref_poller: tracked ref %s missing for %s; skipping",
                tracked_branch,
                repo_id,
            )
            return

        # Tip resolved — mark as attached
        self._last_branch_state[repo_id] = "attached"

        last = getattr(repo_info, "last_indexed_commit", None)
        if tip_sha == last:
            if self._coverage_recoverable(repo_info):
                # Languages the published generation left out can be parsed now;
                # sync indexes only their files (#117). After a failed repair it
                # is a full rebuild, so that waits like any failed build (#233).
                if not self._backed_off(repo_info, tip_sha):
                    logger.info("ref_poller: repairing degraded coverage of %s", repo_id)
                    self._build(
                        self._git_index_manager.sync_repository_index, repo_id, owner, tip_sha
                    )
                return
            self._failed_builds.pop(repo_id, None)
            self._retry_semantics(repo_info, tip_sha)
            return  # nothing changed

        if self._backed_off(repo_info, tip_sha):
            logger.debug("ref_poller: retry of the failed build of %s backed off", repo_id)
            return

        # --- Force-push detection ---
        if last:
            is_ancestor = self._is_ancestor(repo_path, last, tip_sha)
            if not is_ancestor:
                logger.warning(
                    "ref_poller: force-push detected for %s (old=%s new=%s); enqueueing full rescan",
                    repo_id,
                    last,
                    tip_sha,
                )
                self._build(self._git_index_manager.enqueue_full_rescan, repo_id, owner, tip_sha)
                return

        # Normal fast-forward advance
        self._build(self._git_index_manager.sync_repository_index, repo_id, owner, tip_sha)

    def _backed_off(self, repo_info: Any, tip_sha: str) -> bool:
        """Whether this tip failed to build and its next try is not due.

        A new tip, a new registration or a repaired generation ends the wait.
        Another process building it does not: if that build succeeds the tip is
        indexed, and if it fails, trying at once would most likely fail too.
        """
        failed = self._failed_builds.get(repo_info.repository_id)
        return (
            failed is not None
            and failed[0] == (repo_info.registration_id, tip_sha)
            and getattr(repo_info, "staleness_reason", None)
            in {"partial_index_failure", "index_publication_pending"}
            and time.monotonic() < failed[2]
        )

    def _build(self, sync: Callable[..., Any], repo_id: str, owner: str, tip_sha: str) -> None:
        """Sync one repository and back off if that left a failed generation.

        The next sync of a failed generation is a full rebuild, so repeating it
        on every poll rebuilds without end (Consiliency/Code-Index-MCP#145).
        While the generation is usable, a failure before a build began, such as
        a busy writer lock, is cheap and is retried on the next poll. Once the
        generation has failed, such failures lengthen the wait too.
        """
        failed = True
        try:
            result = sync(repo_id, expected_registration_id=owner, require_auto_sync=True)
            failed = getattr(result, "action", None) == "failed"
        finally:
            if failed:
                self._note_failure(repo_id, (owner, tip_sha))

    def _note_failure(self, repo_id: str, build: Tuple[str, str]) -> None:
        info = self._registry.get_repository(repo_id)
        if getattr(info, "staleness_reason", None) != "partial_index_failure":
            return
        previous = self._failed_builds.get(repo_id)
        failures = previous[1] + 1 if previous is not None and previous[0] == build else 1
        delay = min(self._interval * 2.0 ** min(failures, 16), MAX_RETRY_SECONDS)
        self._failed_builds[repo_id] = (build, failures, time.monotonic() + delay)
        logger.warning(
            "ref_poller: build of %s at %s failed (attempt %d); next try in %.0f s",
            repo_id,
            build[1][:12],
            failures,
            delay,
        )

    def _retry_semantics(self, repo_info: Any, tip_sha: str) -> None:
        """Retry unfinished semantic work of a current index a few times.

        Nothing else does so while no commit arrives. The waits are fixed and
        their number is limited, so a dead model server is not called forever.
        """
        repo_id = repo_info.repository_id
        build = (repo_info.registration_id, tip_sha)
        retries = 0
        due: float | None = None
        previous = self._semantic_retries.get(repo_id)
        if previous is not None and previous[0] == build:
            _build, retries, due = previous
            if retries >= len(SEMANTIC_RETRY_SECONDS) or time.monotonic() < due:
                return
        wanted = getattr(self._git_index_manager, "semantic_retry_wanted", None)
        if not callable(wanted) or wanted(repo_info) is not True:
            # Not a new start for the count: another process may only be building.
            return
        if due is None:  # Just seen: whatever stopped it is probably still there.
            due = time.monotonic() + SEMANTIC_RETRY_SECONDS[0]
            self._semantic_retries[repo_id] = (build, 0, due)
            return
        result: Any = None
        called = True
        try:
            result = self._git_index_manager.sync_repository_index(
                repo_id,
                expected_registration_id=repo_info.registration_id,
                require_auto_sync=True,
                retry_semantics=True,
            )
            # A refusal, for example of uncommitted edits, called no model.
            called = getattr(result, "action", None) != "refused"
        except TimeoutError:
            called = False  # Another writer kept the lock, or the poller stops.
            raise
        finally:
            retries += called
            last = retries >= len(SEMANTIC_RETRY_SECONDS)
            wait = SEMANTIC_RETRY_SECONDS[min(retries, len(SEMANTIC_RETRY_SECONDS) - 1)]
            self._semantic_retries[repo_id] = (build, retries, time.monotonic() + wait)
        if getattr(result, "semantic_incomplete", None):
            logger.warning(
                "ref_poller: semantic work of %s is still unfinished after %d automatic "
                "retries; %s",
                repo_id,
                retries,
                (
                    "waiting for the next commit or a manual sync"
                    if last
                    else f"next retry in {wait:.0f} s"
                ),
            )

    def _coverage_recoverable(self, repo_info: Any) -> bool:
        check = getattr(self._git_index_manager, "recoverable_degraded_languages", None)
        if not callable(check):
            return False
        try:
            languages = check(repo_info)
        except Exception as exc:
            logger.warning("ref_poller: coverage check failed (%s)", type(exc).__name__)
            return False
        return isinstance(languages, (set, frozenset)) and bool(languages)

    def _is_ancestor(self, repo_path: Path, old_sha: str, new_sha: str) -> bool:
        """Return True if old_sha is an ancestor of new_sha (normal advance)."""
        result = subprocess.run(
            ["git", "-C", str(repo_path), "merge-base", "--is-ancestor", old_sha, new_sha],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0

    def _read_ref(self, repo_path: Path, branch: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--verify", f"refs/heads/{branch}"],
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError:
            logger.warning(
                "Could not resolve ref refs/heads/%s for repo at %s; skipping",
                branch,
                repo_path,
            )
            return None

    def _current_branch(self, repo_path: Path) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError:
            return None
        value = result.stdout.strip()
        return value if value and value != "HEAD" else None

    def _is_unsupported_worktree(self, repo_path: Path) -> bool:
        classify = getattr(self._repo_resolver, "classify", None)
        if not callable(classify):
            return False
        try:
            readiness = classify(repo_path)
        except Exception:
            return False
        return getattr(readiness, "state", None) == RepositoryReadinessState.UNSUPPORTED_WORKTREE
