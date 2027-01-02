"""Git-aware index manager for commit-synchronized indexing.

This module provides index management that's synchronized with git commits,
supporting incremental updates and artifact management.
"""

import hashlib
import inspect
import json
import logging
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from ..artifacts.commit_artifacts import CommitArtifactManager
from ..artifacts.semantic_namespace import VECTOR_CREATOR_FILE
from ..artifacts.semantic_profiles import mismatch_advice
from ..config.env_vars import (
    QdrantAuthConfigError,
    get_index_generation_retention,
    get_index_git_timeout_seconds,
    get_max_file_size_bytes,
)
from ..config.index_config import (
    INDEXING_DISABLED,
    indexing_disabled,
    indexing_disabled_message,
)
from ..config.settings import ModelEndpointRefused, loggable_failure
from ..core.ignore_patterns import EXCLUDED_DIR_PARTS, build_walker_filter
from ..core.parse_failures import files_to_retry, shown_names
from ..core.path_resolver import PathResolver
from ..core.redaction import redact_secrets
from ..core.repo_context import RepoContext
from ..core.repo_resolver import RepoResolver
from ..dispatcher.dispatcher_enhanced import (
    EnhancedDispatcher,
    IndexResult,
    IndexResultStatus,
    SemanticMutationIncomplete,
    is_grammar_unavailable_result,
    is_unsupported_file_result,
)
from ..health.repo_status import build_health_row
from ..health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadiness,
    RepositoryReadinessState,
    coverage_from_marker,
    fresh_readiness,
    published_grammar_degradation,
    published_semantic_incomplete,
)
from ..indexing.admission import BOUNDED_PATH_POLICY, PLUGIN_MISSING_EXTRA
from ..indexing.change_detector import ChangeDetector, nul_fields, read_git_inventory
from ..indexing.lock_registry import (
    begin_semantic_work,
    clear_rebuild_owner,
    end_rebuild_owner,
    end_semantic_work,
    index_identity,
    kept_index,
    lock_registry,
    record_rebuild_owner,
    risky_semantic_commit,
    unpublished_build,
)
from ..plugins.language_registry import get_language_by_extension
from ..plugins.plugin_factory import PluginFactory
from ..utils import grammar_cache
from ..utils.memory_release import release_rebuild_memory
from .repository_registry import RepositoryRegistry
from .sqlite_store import (
    PRESERVED_CHUNK_TYPE,
    SnapshotStalledError,
    SQLiteStore,
    read_grammar_degradation,
)
from .store_registry import INDEX_FILE_REPLACED, UPDATE_CANCELLED, StoreRegistry


def should_reindex_for_branch(current: Optional[str], tracked: Optional[str]) -> bool:
    """True iff both branches are non-None and equal."""
    if not current or not tracked:
        return False
    return current == tracked


logger = logging.getLogger(__name__)

#: Refusal code of a staged build whose change set was computed for another
#: commit than the HEAD it found (#145); the sync recomputes it.
_COMMIT_MOVED = "commit_moved"
_COMMIT_MOVED_RETRIES = 2
_FORCE_FULL_EXIT_TRACE = "force_full_exit_trace.json"
_RECOVERABLE_REBUILD_STATES = frozenset(
    {
        RepositoryReadinessState.READY,
        RepositoryReadinessState.MISSING_INDEX,
        RepositoryReadinessState.INDEX_EMPTY,
        RepositoryReadinessState.STALE_COMMIT,
        RepositoryReadinessState.CORRUPT_SQLITE,
        RepositoryReadinessState.MISSING_SCHEMA,
        RepositoryReadinessState.MISSING_PROVENANCE,
        # CHUNKERSAFE Lane A: the staged full rebuild builds a fresh stage DB
        # (empty -> current scheme stamped on first write -> os.replace), which
        # naturally yields a clean single-scheme index. Allow it to run for a
        # scheme-mismatched or interrupted-rebuild index so recovery is possible.
        RepositoryReadinessState.SCHEME_MISMATCH,
        RepositoryReadinessState.INDEX_REBUILDING,
    }
)
_QUARANTINE_REBUILD_STATES = frozenset(
    {
        RepositoryReadinessState.CORRUPT_SQLITE,
        RepositoryReadinessState.MISSING_SCHEMA,
        RepositoryReadinessState.MISSING_PROVENANCE,
        # Preserve the pre-rebuild bytes of a scheme-mismatched / half-rebuilt
        # index for forensics before the atomic os.replace overwrites it.
        RepositoryReadinessState.SCHEME_MISMATCH,
        RepositoryReadinessState.INDEX_REBUILDING,
    }
)

# Callback type: (repo_id, current_branch, tracked_branch) -> None
_DriftCallback = Optional[Any]


@dataclass
class ChangeSet:
    """Represents file changes between commits."""

    added: List[str]
    modified: List[str]
    deleted: List[str]
    renamed: List[Tuple[str, str]]  # List of (old_path, new_path)

    def is_empty(self) -> bool:
        """Check if there are no changes."""
        return not (self.added or self.modified or self.deleted or self.renamed)

    def total_changes(self) -> int:
        """Get total number of changed files."""
        return len(self.added) + len(self.modified) + len(self.deleted) + len(self.renamed)


@dataclass
class IndexSyncResult:
    """Result of index synchronization operation."""

    action: str
    commit: str
    files_processed: int = 0
    error: Optional[str] = None
    duration_seconds: float = 0.0
    code: Optional[str] = None
    readiness: Optional[Dict[str, Any]] = None
    semantic: Optional[Dict[str, Any]] = None
    #: Languages the published generation left out because their grammars
    #: were unavailable, as stored in the marker (#117); None when complete.
    degraded_languages: Optional[Dict[str, Any]] = None
    #: Why semantic work is unfinished (``stage`` and ``error``): of the
    #: published generation, whose text is complete, or of a scoped update that
    #: was dropped for that reason alone. None when nothing is missing.
    semantic_incomplete: Optional[Dict[str, Any]] = None
    #: Nothing was published, and the intact previous generation was kept. Its
    #: own commit decides whether it serves; a failed build says so in ``readiness``.
    previous_generation_serving: bool = False
    #: The registry recorded failure against the admitted owner.
    failure_recorded: bool = False
    #: Durable effects of this writer's unpublished generation.
    failed_database_retained: bool = False
    failed_history_recorded: bool = False


@dataclass
class UpdateResult:
    """Result of incremental index update."""

    indexed: int = 0
    deleted: int = 0
    moved: int = 0
    failed: int = 0
    skipped: int = 0
    #: Changed files that no plugin stores (for example a disabled-by-default
    #: language). Ignored exactly as the full walk ignores them (#111).
    ignored: int = 0
    errors: List[str] = None
    semantic: Optional[Dict[str, Any]] = None
    low_level: Optional[Dict[str, Any]] = None
    duration_seconds: float = 0.0
    #: Admitted files left out because their language's grammar was
    #: unavailable (#117). They do not make the result unclean: the whole
    #: language is dropped from the generation and recorded in its marker.
    deferred: int = 0
    degraded_languages: Optional[Dict[str, Dict[str, Any]]] = None
    #: How many of ``failed`` and of ``errors`` are semantic work on files
    #: whose text rows were stored.
    semantic_only_failures: int = 0
    semantic_only_errors: int = 0
    #: The caller cancelled the work; nothing says that it failed.
    cancelled: bool = False

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []
        if self.degraded_languages is None:
            self.degraded_languages = {}

    def defer(self, language: Optional[str], grammars: Any = (), files: int = 1) -> None:
        self.deferred += files
        entry = self.degraded_languages.setdefault(
            language or "unknown", {"grammars": [], "files": 0}
        )
        entry["files"] += files
        entry["grammars"] = sorted(set(entry["grammars"]) | set(grammars or ()))

    @property
    def files_processed(self) -> int:
        return self.indexed + self.deleted + self.moved + self.semantic_only_failures

    @property
    def clean(self) -> bool:
        return self.failed == 0 and self.skipped == 0 and not self.errors

    @property
    def text_clean(self) -> bool:
        """True when all text work succeeded, whatever happened to semantic work."""
        return (
            self.failed == self.semantic_only_failures
            and self.skipped == 0
            and len(self.errors) == self.semantic_only_errors
        )


@dataclass
class RuntimeSnapshot:
    """Temporary backup of the active runtime before a force-full mutation."""

    backup_dir: Path
    db_path: Path
    qdrant_path: Path
    db_existed: bool
    qdrant_existed: bool
    counts_before: Dict[str, int]
    sqlite_sidecars: List[str]


@dataclass
class RuntimeRestoreResult:
    """Outcome of restoring or preserving the active runtime after a blocked run."""

    restored: bool
    mode: str
    counts_before: Dict[str, int]
    counts_after: Dict[str, int]


#: Bounds for the per-file error summary carried by a failed sync's stored error
#: and CLI output (#111).
_SYNC_ERROR_MAX_ITEMS = 5
_SYNC_ERROR_ITEM_CHARS = 300
_SYNC_ERROR_TOTAL_CHARS = 2000


def _safe_error_text(text: object, strip_prefixes: List[str]) -> str:
    """Redact secret-like substrings and absolute checkout/stage prefixes."""
    value = str(text)
    for prefix in sorted(strip_prefixes, key=len, reverse=True):
        if prefix:
            value = value.replace(prefix.rstrip("/\\") + os.sep, "").replace(prefix, "")
    value = redact_secrets(value) or ""
    value = " ".join(value.split())
    if len(value) > _SYNC_ERROR_ITEM_CHARS:
        value = value[: _SYNC_ERROR_ITEM_CHARS - 3] + "..."
    return value


def _format_rebuild_error(
    exc: BaseException,
    result: "UpdateResult",
    *,
    strip_prefixes: List[str],
) -> str:
    """Describe a failed staged rebuild with its message and a bounded error summary."""
    if isinstance(exc, RebuildCancelled):
        return str(exc)
    message = (
        _safe_error_text(exc, strip_prefixes) if isinstance(exc, _DESCRIBED_REBUILD_ERRORS) else ""
    )
    error = f"Staged rebuild failed ({type(exc).__name__}" + (f": {message})" if message else ")")
    errors = [item for item in (result.errors or []) if str(item).strip()]
    if errors:
        details = [
            _safe_error_text(item, strip_prefixes) for item in errors[:_SYNC_ERROR_MAX_ITEMS]
        ]
        error += f"; {len(errors)} file error(s): " + "; ".join(details)
        if len(errors) > _SYNC_ERROR_MAX_ITEMS:
            error += f"; and {len(errors) - _SYNC_ERROR_MAX_ITEMS} more"
    if len(error) > _SYNC_ERROR_TOTAL_CHARS:
        error = error[: _SYNC_ERROR_TOTAL_CHARS - 3] + "..."
    return error


#: Generations this code published or failed, with when each was last live.
#: Only generations recorded here can ever be pruned (#114 review B1).
_GENERATION_HISTORY_FILE = "generation-history.json"
_GENERATION_HISTORY_VERSION = 2
_GENERATION_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
_GENERATION_SIDECARS = ("-wal", "-shm", "-journal")
#: Vector namespaces of generations removed here, one per line with the creator recorded
#: when the namespace was made. Their Qdrant server collections still exist. The removal
#: alone proves nothing: this index folder may be a copy of another machine's.
_RETIRED_VECTORS_FILE = "retired-vector-namespaces.txt"
#: An operator pin: ``generations/<id>.keep`` keeps that generation forever.
_GENERATION_PIN_SUFFIX = ".keep"
#: Files per batch when finishing vectors an earlier update left out.
_SEMANTIC_REPAIR_BATCH = 64
#: Failures in a row (a timeout counts twice) that end such a repair.
_SEMANTIC_REPAIR_FAILURES = 4
#: How often a repair may go on after such failures because the provider still works.
_SEMANTIC_REPAIR_EXTENSIONS = 3
#: Failed (never published) generations kept as evidence, newest first.
_FAILED_GENERATION_RETENTION = 1


def _is_generation_id(value: str) -> bool:
    return bool(_GENERATION_ID_PATTERN.fullmatch(value))


def _read_generation_history(path: Path) -> Dict[str, Dict[str, Any]]:
    """Return recorded generations; a missing or unreadable file records nothing.

    An empty history means nothing is prunable, so losing the file can only
    keep generations, never delete them.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Generation history unreadable (%s); nothing is pruned", type(exc).__name__)
        return {}
    if not isinstance(data, dict) or data.get("version") != _GENERATION_HISTORY_VERSION:
        logger.warning("Generation history has an unknown format; nothing is pruned")
        return {}
    entries: Dict[str, Dict[str, Any]] = {}
    for generation_id, entry in (data.get("generations") or {}).items():
        if (
            isinstance(generation_id, str)
            and _is_generation_id(generation_id)
            and isinstance(entry, dict)
            and entry.get("state") in {"published", "failed"}
            and isinstance(entry.get("recorded_at"), (int, float))
        ):
            entries[generation_id] = {
                "state": entry["state"],
                "recorded_at": float(entry["recorded_at"]),
                "last_live_at": (
                    float(entry["last_live_at"])
                    if isinstance(entry.get("last_live_at"), (int, float))
                    else None
                ),
            }
    return entries


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_generation_history(path: Path, entries: Dict[str, Dict[str, Any]]) -> None:
    """Durably replace the history file (fsync the file, then its directory)."""
    payload = (
        json.dumps(
            {"version": _GENERATION_HISTORY_VERSION, "generations": entries},
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _generation_paths(database: Path) -> List[Path]:
    return [database, *(Path(f"{database}{suffix}") for suffix in _GENERATION_SIDECARS)]


def _discard_idle_sidecars(database: Path) -> None:
    """Let SQLite remove the WAL sidecars that a closed read-only reader left behind.

    A ``mode=ro`` connection creates ``-wal``/``-shm`` but cannot remove them on
    close, so their presence alone does not prove a reader. Closing a read-write
    connection removes them only when no other connection has the database open.
    """
    if not any(path.exists() for path in _generation_paths(database)[1:]):
        return
    uri = database.resolve().as_uri() + "?mode=rw"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as connection:
            connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as exc:
        # The sidecars stay, so the generation still counts as held.
        logger.debug("Sidecars of %s kept (%s)", database.name, type(exc).__name__)


def _generations_held_open(databases: List[Path]) -> set:
    """Return the databases an active reader may still hold.

    A database counts as held when any of its SQLite sidecars remains after
    :func:`_discard_idle_sidecars` (an open WAL connection keeps them), or,
    where ``/proc`` is available, when any process this user can inspect has the
    database or a sidecar open. On POSIX an unlinked file stays readable to an
    existing descriptor, and the previous generation is always retained. A
    reader the scan cannot see (another user's process, or a platform without
    ``/proc``) is protected by SQLite's locks once it has read. If it has only
    opened a generation outside the retention window, its first read can fail.
    """
    for candidate in databases:
        _discard_idle_sidecars(candidate)
    held = {
        database
        for database in databases
        if any(path.exists() for path in _generation_paths(database)[1:])
    }
    remaining = {
        str(path): database
        for database in databases
        if database not in held
        for path in _generation_paths(database)
    }
    proc = Path("/proc")
    if not remaining or not proc.is_dir():
        return held
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            descriptors = os.listdir(process / "fd")
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                target = os.readlink(process / "fd" / descriptor)
            except OSError:
                continue
            database = remaining.get(target.removesuffix(" (deleted)"))
            if database is not None:
                held.add(database)
        if len(held) == len(databases):
            break
    return held


def _record_retired_vector_namespaces(database: Path) -> None:
    """Remember a generation's vector namespaces and their creators before it is removed.

    A failure or a missing creator only means that its collections are later reported
    as unknown.
    """
    try:
        lines = [
            f"{path.parent.name} {path.read_text(encoding='utf-8').strip()}\n"
            for path in sorted(database.with_suffix(".semantic").glob(f"*/*/{VECTOR_CREATOR_FILE}"))
        ]
        if not lines:
            return
        with (database.parent / _RETIRED_VECTORS_FILE).open("a", encoding="utf-8") as handle:
            handle.writelines(lines)
            handle.flush()
            os.fsync(handle.fileno())
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Retired vector namespaces not recorded (%s)", type(exc).__name__)


def read_retired_vector_namespaces(directory: Path) -> Set[Tuple[str, str]]:
    """Return (namespace, creator) of the generations removed from this directory."""
    try:
        lines = (directory / _RETIRED_VECTORS_FILE).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError, UnicodeDecodeError:
        return set()
    pairs = (line.partition(" ") for line in lines)
    return {(name, creator) for name, _, creator in pairs if _is_generation_id(name) and creator}


def _remove_generation_files(database: Path) -> Optional[int]:
    """Remove one generation's semantic directory, sidecars and database.

    The database goes last, so an interrupted removal leaves a recorded
    generation that the next prune retries instead of orphaned sidecars.
    Returns the bytes freed, or ``None`` when the database could not be removed
    (for example a Windows reader still holds it).
    """
    freed = 0
    semantic = database.with_suffix(".semantic")
    if semantic.is_dir() and not semantic.is_symlink():
        for root, _dirs, files in os.walk(semantic):
            for name in files:
                try:
                    freed += (Path(root) / name).stat().st_size
                except OSError:
                    pass
        shutil.rmtree(semantic, ignore_errors=True)
        if semantic.exists():
            # Keep the database and its history record so the next prune
            # retries; deleting them now would orphan the semantic directory
            # forever (#129 re-check nit).
            logger.warning("Generation semantic directory kept: %s", semantic.name)
            return None
    for path in reversed(_generation_paths(database)):
        try:
            size = path.stat().st_size
            path.unlink()
            freed += size
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Generation file kept (%s): %s", type(exc).__name__, path.name)
            if path == database:
                return None
    return freed


#: Test-only seam for the installed-wheel shutdown smoke: when both are set and
#: the hold file exists, the staged rebuild parks at that checkpoint (writing
#: ``<hold file>.held``) until the file is removed or shutdown is requested.
#: This makes "a writer is in flight when shutdown starts" deterministic without
#: relying on a fixture being slow enough. Unset in production, it is a no-op.
_REBUILD_HOLD_STAGE_ENV = "MCP_TEST_REBUILD_HOLD_STAGE"
_REBUILD_HOLD_FILE_ENV = "MCP_TEST_REBUILD_HOLD_FILE"


class RebuildShutdownRequested(RuntimeError):
    """The owning service is shutting down; abandon the unpublished generation."""


class StagedRebuildError(RuntimeError):
    """A staged rebuild refused to publish; its message is fixed, safe text."""

    code: Optional[str] = None


class RebuildCancelled(StagedRebuildError):
    """The caller cancelled the update before it was published."""


class GrammarUnavailableRebuildError(StagedRebuildError):
    """Every admitted file was deferred for an unavailable grammar or extra (#117)."""

    code = grammar_cache.GRAMMAR_UNAVAILABLE

    def __init__(self, marker: Dict[str, Any]) -> None:
        missing = _left_out_needs(marker["languages"])
        super().__init__(
            f"Every admitted file needs something that is unavailable: {', '.join(missing) or 'unknown'}. "
            f"{PluginFactory.missing_advice(missing)} Then reindex"
        )


def _left_out_needs(languages: Dict[str, Dict[str, Any]]) -> List[str]:
    """Grammars and packages that the left-out ``languages`` of a marker lack."""
    return sorted({name for entry in languages.values() for name in entry["grammars"]})


def _left_out_notice(languages: Dict[str, Dict[str, Any]], admitted: Iterable[str]) -> str:
    """Which files of the left-out ``languages`` are not in the index, why, and what helps."""
    paths: Dict[str, List[str]] = {}
    for path in admitted:
        paths.setdefault(get_language_by_extension(Path(path).suffix.lower()) or "", []).append(
            path
        )
    needs = _left_out_needs(languages)
    files = "; ".join(
        f"{entry['deferred_files']} in {name} ({shown_names(paths.get(name, ()))})"
        for name, entry in languages.items()
    )
    return (
        "Published with degraded coverage: files left out because their plugin lacks "
        f"{', '.join(needs)}: {files}. {PluginFactory.missing_advice(needs)} "
        "The next sync then indexes them"
    )


#: Code of a refused restore whose artifact does not cover the committed inputs.
ARTIFACT_INCOMPLETE = "artifact_incomplete"


class ArtifactIncompleteError(StagedRebuildError):
    """A restored artifact lacks admitted committed files (#117 review)."""

    code = ARTIFACT_INCOMPLETE


#: Exceptions whose messages are authored here and safe to store and print.
#: Other exception text (OS, SQLite, plugin errors) can carry private detail, so
#: only their type is reported; per-file detail comes from ``UpdateResult.errors``.
_DESCRIBED_REBUILD_ERRORS = (
    ModelEndpointRefused,
    QdrantAuthConfigError,
    RebuildShutdownRequested,
    SnapshotStalledError,
    StagedRebuildError,
)


class SemanticStageError(StagedRebuildError):
    """Only semantic work failed; the published generation is still intact and current."""

    def __init__(self, message: str, *, stage: str = "failed"):
        super().__init__(message)
        self.stage = stage


class RetainedVectorsLost(StagedRebuildError):
    """The vector store answered, but no longer holds vectors the index refers to."""


class RetainedVectorsUnmatched(StagedRebuildError):
    """The stored vectors were written under other semantic settings."""


#: How often a running git subprocess is checked for shutdown and its deadline.
_GIT_POLL_SECONDS = 0.25
#: How long to wait for a killed git process group to release its pipes.
_GIT_REAP_SECONDS = 5.0
#: How long the best-effort Windows ``taskkill /T`` may take.
_GIT_TASKKILL_SECONDS = 5.0
#: Platform switch for the git process-tree handling; tests replace it.
_WINDOWS = os.name == "nt"
#: Minimum spacing of snapshot heartbeats written into the force-full trace.
_SNAPSHOT_TRACE_HEARTBEAT_SECONDS = 5.0
#: Minimum spacing of snapshot progress log lines.
_SNAPSHOT_LOG_HEARTBEAT_SECONDS = 30.0
#: Clock for git deadlines and snapshot heartbeats; tests replace it.
_monotonic = time.monotonic


class GitAwareIndexManager:
    """Manages indexes synchronized with git commits."""

    def __init__(
        self,
        registry: RepositoryRegistry,
        dispatcher: Optional[EnhancedDispatcher] = None,
        repo_resolver: Optional[RepoResolver] = None,
        store_registry: Optional[StoreRegistry] = None,
    ):
        self.registry = registry
        self.dispatcher = dispatcher
        self.repo_resolver = repo_resolver
        if isinstance(repo_resolver, RepoResolver):
            repo_resolver._index_manager = self
        self.store_registry = store_registry
        if (
            isinstance(dispatcher, EnhancedDispatcher)
            and dispatcher._semantic_enabled
            and dispatcher._semantic_registry is None
        ):
            from ..utils.semantic_indexer_registry import SemanticIndexerRegistry

            dispatcher._semantic_registry = SemanticIndexerRegistry(registry)
        self.artifact_manager = CommitArtifactManager()
        # Wired post-construction by MultiRepositoryWatcher to avoid circular import.
        # Signature: (repo_id: str, current_branch: str, tracked_branch: str) -> None
        self.on_branch_drift: _DriftCallback = None
        # repo_id -> (registration, commit) of this manager's last failed build.
        self.failed_builds: Dict[str, Tuple[Optional[str], str]] = {}
        self._shutdown_event = threading.Event()

    @property
    def _shutdown(self) -> threading.Event:
        event = self.__dict__.get("_shutdown_event")
        if event is None:
            event = self.__dict__.setdefault("_shutdown_event", threading.Event())
        return event

    @property
    def _staged_grammar(self) -> threading.local:
        local = self.__dict__.get("_staged_grammar_local")
        if local is None:
            local = self.__dict__.setdefault("_staged_grammar_local", threading.local())
        return local

    @contextmanager
    def _staged_grammar_scope(self, availability: Optional[grammar_cache.GrammarAvailability]):
        """Opt this thread's staged walk in to per-language degradation (#117).

        The snapshot reaches ``_full_index`` / ``_incremental_index_update``
        through this scope, not their call signature, so it applies even when
        it is complete: a grammar that becomes unavailable mid-build then
        defers its language instead of failing the whole build, exactly as
        if it had been missing at the start. Overrides and test doubles of
        those methods keep their signatures.
        """
        local = self._staged_grammar
        previous = getattr(local, "availability", None)
        local.availability = availability
        try:
            yield
        finally:
            local.availability = previous

    def _scoped_grammar_availability(
        self, explicit: Optional[grammar_cache.GrammarAvailability]
    ) -> Optional[grammar_cache.GrammarAvailability]:
        if explicit is not None:
            return explicit
        return getattr(self._staged_grammar, "availability", None)

    def request_shutdown(self) -> None:
        """Ask in-flight staged rebuilds to stop before they publish.

        The owning service calls this when shutdown starts. A rebuild stops
        between files and at every pre-publication checkpoint, abandoning its
        staged generation (the active index is untouched), so the service's
        graceful cleanup finishes inside the shutdown grace window instead of
        waiting for a full rebuild and then being force-exited
        (#116 review S1).
        """
        self._shutdown.set()

    def shutdown_requested(self) -> bool:
        return self._shutdown.is_set()

    @staticmethod
    def _disabled_refusal(repo_info: Any) -> Optional[IndexSyncResult]:
        """Refuse a repository whose ``.mcp-index.json`` turns indexing off.

        Checked before anything is written, so the registry, the force-full
        trace and an existing index all stay as they are. Entry points check
        before they take the writer lock, which would create a file in the
        repository and can wait for a running build, and again under it.
        """
        if repo_info is None or not indexing_disabled(repo_info.path):
            return None
        return IndexSyncResult(
            action="refused",
            commit="",
            code=INDEXING_DISABLED,
            error=indexing_disabled_message(repo_info.path),
        )

    def sync_repository_index(
        self,
        repo_id: str,
        force_full: bool = False,
        bypass_branch_guard: bool = False,
        *,
        expected_registration_id: Optional[str] = None,
        require_auto_sync: bool = False,
        reason: Optional[str] = None,
        retry_semantics: bool = False,
        operator_request: bool = False,
    ) -> IndexSyncResult:
        """Serialize repository synchronization through the shared per-repo lock.

        ``reason`` says why the caller asked; it is logged, and recorded in the
        force-full trace, whenever the sync ends up choosing a full rebuild
        (Consiliency/Code-Index-MCP#145). ``retry_semantics`` lets an automatic
        sync retry unfinished semantic work of a current index, where
        :meth:`semantic_retry_wanted` allows it. ``operator_request`` marks a
        forced build that an operator asked for although it also passes
        ``require_auto_sync`` (``sync --all``): it does the semantic work even
        if that may have ended the previous build's process.
        """
        repo = self.registry.get_repository(repo_id)
        refusal = self._disabled_refusal(repo)
        if refusal is not None:
            return refusal
        with lock_registry.acquire(repo_id, repo_path=repo.path if repo else None):
            return self._sync_repository_index_locked(
                repo_id,
                force_full=force_full,
                bypass_branch_guard=bypass_branch_guard,
                expected_registration_id=expected_registration_id,
                require_auto_sync=require_auto_sync,
                reason=reason,
                **({"retry_semantics": True} if retry_semantics else {}),
                **({"operator_request": True} if operator_request else {}),
            )

    def repair_repository_drift(
        self,
        repo_id: str,
        *,
        created: Any = (),
        modified: Any = (),
        deleted: Any = (),
        observed_commit: Optional[str] = None,
        observed_index_path: Optional[str] = None,
        expected_registration_id: Optional[str] = None,
        require_auto_sync: bool = False,
    ) -> IndexSyncResult:
        """Repair sweep-detected drift by re-indexing only the drifted paths.

        ``observed_commit`` and ``observed_index_path`` are the commit and
        published generation the sweep compared. If either changed before the
        repository lock was acquired, the drift belongs to another tree or
        generation and is not applied; the next sweep recomputes it.

        The watcher sweep compares the clean committed tree with the published
        rows. When HEAD is still the indexed commit, the drifted paths are the
        whole difference, so they are projected onto the live generation as an
        incremental change set instead of rebuilding every file (#145). When
        HEAD has moved, or the index cannot take an incremental change, the
        ordinary sync decides; a targeted repair that fails falls back to a
        full rebuild whose reason is logged.
        """
        repo = self.registry.get_repository(repo_id)
        refusal = self._disabled_refusal(repo)
        if refusal is not None:
            return refusal
        with lock_registry.acquire(repo_id, repo_path=repo.path if repo else None):
            return self._repair_repository_drift_locked(
                repo_id,
                created=sorted(set(created)),
                modified=sorted(set(modified)),
                deleted=sorted(set(deleted)),
                observed_commit=observed_commit,
                observed_index_path=observed_index_path,
                expected_registration_id=expected_registration_id,
                require_auto_sync=require_auto_sync,
            )

    def _repair_repository_drift_locked(
        self,
        repo_id: str,
        *,
        created: List[str],
        modified: List[str],
        deleted: List[str],
        observed_commit: Optional[str] = None,
        observed_index_path: Optional[str] = None,
        expected_registration_id: Optional[str],
        require_auto_sync: bool,
    ) -> IndexSyncResult:
        drift = f"{len(created)} created, {len(modified)} modified, {len(deleted)} deleted"
        sync_kwargs = {
            "expected_registration_id": expected_registration_id,
            "require_auto_sync": require_auto_sync,
        }
        repo_info = self.registry.get_repository(repo_id)
        if repo_info is None:
            return IndexSyncResult(
                action="failed", commit="", error=f"Repository not found: {repo_id}"
            )
        if (
            expected_registration_id is not None
            and repo_info.registration_id != expected_registration_id
        ):
            return IndexSyncResult(
                action="refused", commit="", error="Repository registration changed"
            )
        if require_auto_sync and (not repo_info.auto_sync or not repo_info.active):
            return IndexSyncResult(action="refused", commit="", error="Automatic sync disabled")
        refusal = self._disabled_refusal(repo_info)
        if refusal is not None:
            return refusal
        git_state = self.registry.update_git_state(repo_id)
        current_commit = git_state.get("commit") if git_state else None
        current_branch = git_state.get("branch") if git_state else None
        last_indexed_commit = repo_info.last_indexed_commit
        stale = []
        if observed_commit is not None and observed_commit != current_commit:
            stale.append(
                f"HEAD moved from {observed_commit[:12]} to {(current_commit or '?')[:12]}"
            )
        # A swept commit that is the current HEAD but not the indexed commit
        # is not stale: the sweep found a committed change that nothing has
        # indexed yet. The drift paths are not applied to the older
        # generation; the ordinary incremental sync below computes the change
        # set from the indexed commit to HEAD (#163).
        if observed_index_path is not None and (
            not repo_info.index_path
            or Path(repo_info.index_path).resolve(strict=False)
            != Path(observed_index_path).resolve(strict=False)
        ):
            stale.append("the published generation changed after the sweep")
        if stale:
            # The drift was computed against another tree or generation;
            # applying it could delete rows that are valid now (#145 review).
            logger.info(
                "Not applying sweep drift in %s (%s): %s; the next sweep recomputes it",
                repo_id,
                drift,
                "; ".join(stale),
            )
            return IndexSyncResult(
                action="refused",
                commit=current_commit or "",
                code="sweep_drift_stale",
                error="Sweep drift no longer matches the indexed commit or generation",
            )
        if (
            not current_commit
            or current_commit != last_indexed_commit
            or repo_info.staleness_reason
            or not self._index_exists(repo_info)
            or not self._git_source_unchanged(
                Path(repo_info.path), current_commit, current_branch or repo_info.tracked_branch
            )
        ):
            logger.info(
                "Sweep drift in %s (%s) is not a targeted repair (HEAD %s, indexed %s); "
                "running an ordinary sync",
                repo_id,
                drift,
                (current_commit or "unknown")[:12],
                (last_indexed_commit or "none")[:12],
            )
            return self._sync_repository_index_locked(
                repo_id, reason=f"watcher sweep drift ({drift})", **sync_kwargs
            )
        conflicts = self._deletions_present_in_tree(
            repo_id, Path(repo_info.path), current_commit, deleted
        )
        if conflicts:
            # The sweep saw these paths missing from disk, yet the indexed
            # commit still holds them and the indexer would store them (for
            # example a case-only spelling mismatch on a case-insensitive
            # filesystem). Never publish such a deletion; rebuild from the
            # tree instead (#145 review).
            reason = (
                f"sweep_deletion_conflicts_with_tree: {len(conflicts)} path(s) the sweep "
                f"reports deleted are committed and admitted (sample {conflicts[:5]})"
            )
            return self._sync_repository_index_locked(
                repo_id, force_full=True, reason=reason, **sync_kwargs
            )
        logger.info(
            "Repairing sweep drift in %s at %s by re-indexing the drifted paths only (%s)",
            repo_id,
            current_commit[:12],
            drift,
        )
        result = self._rebuild_repository_index_locked(
            repo_id,
            changes=ChangeSet(added=created, modified=modified, deleted=deleted, renamed=[]),
            changes_commit=current_commit,
            expected_registration_id=repo_info.registration_id,
            require_auto_sync=require_auto_sync,
            text_only=require_auto_sync
            and risky_semantic_commit(
                unpublished_build(
                    Path(repo_info.path),
                    registration_id=repo_info.registration_id,
                    published_generation=repo_info.index_generation,
                )
            )
            is not None,
        )
        if result.action in {"incremental_update", "refused"}:
            return result
        reason = (
            f"targeted repair of watcher sweep drift ({drift}) did not complete: "
            f"{result.error or result.action}"
        )
        return self._sync_repository_index_locked(
            repo_id, force_full=True, reason=reason, **sync_kwargs
        )

    def _sync_repository_index_locked(
        self,
        repo_id: str,
        force_full: bool = False,
        bypass_branch_guard: bool = False,
        *,
        expected_registration_id: Optional[str] = None,
        require_auto_sync: bool = False,
        reason: Optional[str] = None,
        retry_semantics: bool = False,
        operator_request: bool = False,
    ) -> IndexSyncResult:
        """Sync under the repository lock; a force-full run owns a fresh trace.

        The force-full trace is reset here, before any check that can refuse
        or fail the run, and every outcome that never reached the staged
        rebuild's own closeout is written as a terminal trace, so status never
        shows a previous run's fields for a new attempt (#112).
        """
        kwargs = {
            "force_full": force_full,
            "bypass_branch_guard": bypass_branch_guard,
            "expected_registration_id": expected_registration_id,
            "require_auto_sync": require_auto_sync,
            "reason": reason,
            **({"retry_semantics": True} if retry_semantics else {}),
            **({"operator_request": True} if operator_request else {}),
        }
        repo_info = self.registry.get_repository(repo_id)
        refusal = self._disabled_refusal(repo_info)
        if refusal is not None:
            return refusal
        trace_repo = repo_info if force_full else None
        # A queued job from an old registration (or one whose automatic sync
        # was turned off) is refused below without running; it must not reset
        # or close the trace that belongs to the current registration.
        if trace_repo is not None and (
            (
                expected_registration_id is not None
                and trace_repo.registration_id != expected_registration_id
            )
            or (require_auto_sync and (not trace_repo.auto_sync or not trace_repo.active))
        ):
            trace_repo = None
        if trace_repo is None:
            return self._sync_repository_index_unwrapped(repo_id, **kwargs)
        indexed_before = trace_repo.last_indexed_commit
        try:
            self._start_force_full_exit_trace(
                trace_repo,
                self._force_full_started_trace(
                    trace_repo.current_commit,
                    indexed_before,
                    registration_id=self._trace_registration_id(trace_repo),
                    reason=reason,
                ),
            )
        except OSError as exc:
            logger.warning("Force-full trace unavailable (%s)", type(exc).__name__)
        try:
            result = self._sync_repository_index_unwrapped(repo_id, **kwargs)
        except BaseException:
            if self._force_full_trace_owned_by(trace_repo):
                self._close_force_full_trace_safely(
                    self._finalize_running_force_full_trace_as_interrupted,
                    repo_info=trace_repo,
                    current_commit=trace_repo.current_commit,
                    indexed_commit_before=indexed_before,
                )
            raise
        self._close_force_full_trace_safely(
            self._terminalize_unadmitted_force_full_trace, trace_repo, result
        )
        return result

    @staticmethod
    def _trace_registration_id(repo_info: Any) -> Optional[str]:
        registration_id = getattr(repo_info, "registration_id", None)
        return registration_id if isinstance(registration_id, str) else None

    def _force_full_trace_owned_by(self, repo_info: Any) -> bool:
        """Whether the stored trace was started by this registration."""
        try:
            trace = self._read_force_full_exit_trace(repo_info) or {}
        except OSError:
            return False
        return trace.get("registration_id") == self._trace_registration_id(repo_info)

    @staticmethod
    def _force_full_started_trace(
        current_commit: Optional[str],
        indexed_commit_before: Optional[str],
        *,
        registration_id: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "registration_id": registration_id,
            "full_rebuild_reason": reason or "force_full requested",
            "status": "running",
            "stage": "force_full_started",
            "stage_family": "lexical",
            "current_commit": current_commit,
            "indexed_commit_before": indexed_commit_before,
            "last_progress_path": None,
            "in_flight_path": None,
            "summary_call_timed_out": False,
            "summary_call_file_path": None,
            "summary_call_chunk_ids": [],
            "summary_call_timeout_seconds": None,
            "blocker_source": "lexical_mutation",
            "process_id": os.getpid(),
        }

    @staticmethod
    def _close_force_full_trace_safely(close: Any, *args: Any, **kwargs: Any) -> None:
        try:
            close(*args, **kwargs)
        except Exception as exc:
            logger.warning("Force-full trace closeout unavailable (%s)", type(exc).__name__)

    def _terminalize_unadmitted_force_full_trace(
        self, repo_info: Any, result: IndexSyncResult
    ) -> None:
        """Close a trace the staged rebuild never closed (refused or failed early)."""
        if result.action in {"full_index", "incremental_update"}:
            return
        trace = self._read_force_full_exit_trace(repo_info) or {}
        if trace.get("status") != "running":
            return
        if trace.get("registration_id") != self._trace_registration_id(repo_info):
            return  # another registration's trace: never close it
        self._write_force_full_exit_trace(
            repo_info,
            {
                "status": "completed",
                "stage": "force_full_failed" if result.action == "failed" else "force_full_refused",
                "stage_family": "final_closeout",
                "current_commit": result.commit or trace.get("current_commit"),
                "blocker_source": "admission",
                "result_action": result.action,
                "result_code": result.code,
                "runtime_restore_performed": False,
                "runtime_restore_declined_reason": "old_generation_retained",
            },
        )

    def _sync_repository_index_unwrapped(self, repo_id: str, **kwargs: Any) -> IndexSyncResult:
        """Sync, recomputing the change set when HEAD moves before staging.

        A change set is valid only for the commit it was computed against.
        When HEAD moves between the inventory and the staged build (a
        ``git pull`` whose file events start a sync mid-checkout), the build
        refuses with ``commit_moved`` and the sync is recomputed against the
        new HEAD instead of publishing the old change set under the new
        commit (#145).
        """
        result = self._sync_repository_index_attempt(repo_id, **kwargs)
        for _attempt in range(_COMMIT_MOVED_RETRIES):
            if result.code != _COMMIT_MOVED:
                break
            result = self._sync_repository_index_attempt(repo_id, **kwargs)
        return result

    def _sync_repository_index_attempt(
        self,
        repo_id: str,
        force_full: bool = False,
        bypass_branch_guard: bool = False,
        *,
        expected_registration_id: Optional[str] = None,
        require_auto_sync: bool = False,
        reason: Optional[str] = None,
        retry_semantics: bool = False,
        operator_request: bool = False,
    ) -> IndexSyncResult:
        """Sync index with repository's current git state.

        Args:
            repo_id: Repository ID
            force_full: Force full reindex instead of incremental
            bypass_branch_guard: Compatibility parameter; production sync paths always
                respect the tracked-branch guard.

        Returns:
            IndexSyncResult
        """
        start_time = datetime.now()

        repo_info = self.registry.get_repository(repo_id)
        if not repo_info:
            return IndexSyncResult(
                action="failed", commit="", error=f"Repository not found: {repo_id}"
            )
        if (
            expected_registration_id is not None
            and repo_info.registration_id != expected_registration_id
        ):
            return IndexSyncResult(
                action="refused", commit="", error="Repository registration changed"
            )

        repo_path = Path(repo_info.path)
        if require_auto_sync and (not repo_info.auto_sync or not repo_info.active):
            return IndexSyncResult(action="refused", commit="", error="Automatic sync disabled")
        index_exists_before_mutation = self._index_exists(repo_info)

        # Update current git state
        git_state = self.registry.update_git_state(repo_id)
        current_commit = git_state.get("commit") if git_state else None
        if not current_commit:
            return IndexSyncResult(action="failed", commit="", error="Failed to get current commit")

        repo_info.current_commit = current_commit
        repo_info.current_branch = git_state.get("branch") or None
        last_indexed_commit = repo_info.last_indexed_commit
        current_branch = getattr(repo_info, "current_branch", None)

        if not should_reindex_for_branch(current_branch, repo_info.tracked_branch):
            # Distinguish true drift (both non-None, different) from unconfigured (tracked is None)
            if (
                current_branch
                and repo_info.tracked_branch
                and current_branch != repo_info.tracked_branch
            ):
                logger.warning(
                    "branch.drift.detected",
                    extra={
                        "repo_id": repo_id,
                        "current_branch": current_branch,
                        "tracked_branch": repo_info.tracked_branch,
                    },
                )
                readiness = RepositoryReadiness(
                    state=RepositoryReadinessState.WRONG_BRANCH,
                    repository_id=repo_id,
                    repository_name=getattr(repo_info, "name", None),
                    registered_path=str(Path(repo_info.path).resolve(strict=False)),
                    tracked_branch=repo_info.tracked_branch,
                    current_branch=current_branch,
                    current_commit=current_commit,
                    last_indexed_commit=last_indexed_commit,
                    index_path=(
                        str(Path(repo_info.index_path).resolve(strict=False))
                        if getattr(repo_info, "index_path", None)
                        else None
                    ),
                    remediation=(
                        f"Switch to the tracked branch '{repo_info.tracked_branch}' "
                        "or register the intended repository path."
                    ),
                )
                return IndexSyncResult(
                    action="wrong_branch",
                    commit=current_commit,
                    duration_seconds=(datetime.now() - start_time).total_seconds(),
                    code=RepositoryReadinessState.WRONG_BRANCH.value,
                    readiness=readiness.to_dict(),
                )
            return IndexSyncResult(
                action="refused",
                commit=current_commit,
                code="branch_unavailable",
                error="Check out the tracked branch and verify the repository registration.",
                duration_seconds=(datetime.now() - start_time).total_seconds(),
            )

        # If semantic work may have ended the process of an earlier build, publish
        # text first unless the operator forces a full build: repeating that work
        # could end this process too. The warning stands until a build publishes,
        # so it outlives a text build that fails or is stopped. An automatic
        # full build, after a force-push, would repeat the work on every restart.
        last_build = unpublished_build(
            repo_path,
            registration_id=repo_info.registration_id,
            published_generation=repo_info.index_generation,
        )
        risky_commit = risky_semantic_commit(last_build)
        text_only = risky_commit is not None and not (
            force_full and (operator_request or not require_auto_sync)
        )
        readiness = ReadinessClassifier.classify_registered(repo_info)
        if readiness.state not in {
            RepositoryReadinessState.READY,
            RepositoryReadinessState.STALE_COMMIT,
        }:
            return self._rebuild_repository_index_locked(
                repo_id,
                force_full=force_full,
                expected_registration_id=repo_info.registration_id,
                require_auto_sync=require_auto_sync,
                full_reason=(
                    f"readiness is {readiness.state.value}"
                    + (f"; forced: {reason}" if force_full and reason else "")
                ),
                text_only=text_only,
            )

        # A build or restore that died left the published generation intact, so
        # only the changes since then are indexed, unless it followed a failed
        # build: that failure stands until a full build succeeds.
        index_file = index_identity(repo_info.index_path, repo_info.index_generation)
        interrupted = (
            repo_info.staleness_reason == "index_publication_pending"
            and kept_index(repo_info) is not None
        )
        if interrupted and last_build is not None and last_build.get("after_failure") is True:
            repo_info.staleness_reason = "partial_index_failure"
            interrupted = False
        semantic_incomplete = (
            self._published_semantic_incomplete(repo_info)
            if getattr(self.dispatcher, "_semantic_enabled", False) is True
            else None
        )
        if (
            interrupted
            and not force_full
            and readiness.ready
            and current_commit == last_indexed_commit
        ):
            # Nothing is left to index, so the published generation simply
            # goes back into service. The next request may retry semantics.
            if self._release_generation(
                repo_info, index_file, error="The previous update did not finish"
            ):
                repo_info.staleness_reason = None
            else:  # It is not the index that build left behind any more.
                repo_info.staleness_reason = "partial_index_failure"
                interrupted = False

        # Matching provenance is insufficient when the database is not ready.
        if (
            current_commit == last_indexed_commit
            and readiness.ready
            and not force_full
            and not repo_info.staleness_reason
            and index_exists_before_mutation
            and self._git_source_unchanged(repo_path, current_commit, current_branch)
        ):
            recoverable = self.recoverable_degraded_languages(repo_info)
            if recoverable:
                # Grammars for left-out languages arrived: index only their
                # files through an empty-change-set incremental build, so no
                # other language's rows or chunk ids change (#117).
                logger.info(
                    "Repairing degraded coverage of %s: %s", repo_id, ", ".join(sorted(recoverable))
                )
                return self._rebuild_repository_index_locked(
                    repo_id,
                    changes=ChangeSet(added=[], modified=[], deleted=[], renamed=[]),
                    changes_commit=current_commit,
                    expected_registration_id=repo_info.registration_id,
                    require_auto_sync=require_auto_sync,
                    text_only=text_only,
                )
            if (
                semantic_incomplete
                and not interrupted
                and (
                    not require_auto_sync
                    or (retry_semantics and self.semantic_retry_wanted(repo_info))
                )
            ):
                # Other automatic same-commit syncs (one per file event) only
                # report it: retrying there would repeat provider calls and
                # create a vector collection each time. The ref poller asks a
                # limited number of times, and the next commit retries too.
                logger.info("Retrying unfinished semantic work of %s", repo_id)
                return self._rebuild_repository_index_locked(
                    repo_id,
                    changes=ChangeSet(added=[], modified=[], deleted=[], renamed=[]),
                    changes_commit=current_commit,
                    expected_registration_id=repo_info.registration_id,
                    require_auto_sync=require_auto_sync,
                    semantic_retry=True,
                )
            return IndexSyncResult(
                action="up_to_date",
                commit=current_commit,
                duration_seconds=(datetime.now() - start_time).total_seconds(),
                semantic_incomplete=semantic_incomplete,
            )

        if repo_info.artifact_enabled and not force_full:
            if self._has_remote_artifact(repo_id, current_commit):
                if self._download_commit_index(repo_id, current_commit):
                    return IndexSyncResult(
                        action="downloaded",
                        commit=current_commit,
                        duration_seconds=(datetime.now() - start_time).total_seconds(),
                    )
        changes = None
        full_reason = None
        if force_full:
            full_reason = f"forced: {reason or 'force_full requested'}"
        elif not last_indexed_commit:
            full_reason = "no previously indexed commit"
        elif not index_exists_before_mutation:
            full_reason = "no durable index to update"
        elif not interrupted and repo_info.staleness_reason in {
            "index_publication_pending",
            "partial_index_failure",
        }:
            full_reason = f"previous generation left {repo_info.staleness_reason}"
        elif (published_grammar_degradation(Path(repo_info.index_path)) or {}).get("unreadable"):
            full_reason = "grammar-degradation marker unreadable"
        else:
            try:
                self._rebuild_checkpoint("change_inventory")
                candidate = self._get_changed_files(repo_path, last_indexed_commit, current_commit)
                policy_paths = candidate.added + candidate.modified + candidate.deleted
                policy_paths += [path for pair in candidate.renamed for path in pair]
                if any(
                    Path(path).name in {".gitignore", ".mcp-index-ignore", BOUNDED_PATH_POLICY}
                    for path in policy_paths
                ):
                    full_reason = "ignore policy changed"
                elif self._should_full_reindex(repo_path, candidate):
                    full_reason = (
                        f"{candidate.total_changes()} changed paths are at least half "
                        "of the tracked files"
                    )
                else:
                    changes = candidate
                self._rebuild_checkpoint("change_inventory_complete")
            except RebuildShutdownRequested:
                return IndexSyncResult(
                    action="failed",
                    commit=current_commit,
                    error="Service shutdown requested during change inventory",
                )
            except OSError, subprocess.SubprocessError:
                full_reason = "change inventory unavailable"
        if changes is not None and risky_commit == last_indexed_commit != current_commit:
            # That build's commit was already published, so the changes since then
            # are new work. Text first would drop all vectors to avoid nothing. If
            # this ends the process as well, the record names the new commit.
            text_only = False
        return self._rebuild_repository_index_locked(
            repo_id,
            changes=changes,
            changes_commit=current_commit if changes is not None else None,
            force_full=force_full,
            expected_registration_id=repo_info.registration_id,
            require_auto_sync=require_auto_sync,
            full_reason=full_reason,
            text_only=text_only,
        )

    def rebuild_repository_index(self, repo_id: str) -> IndexSyncResult:
        """Build a full sibling index and publish it atomically for one repository."""
        repo = self.registry.get_repository(repo_id)
        refusal = self._disabled_refusal(repo)
        if refusal is not None:
            return refusal
        with lock_registry.acquire(repo_id, repo_path=repo.path if repo else None):
            return self._rebuild_repository_index_locked(
                repo_id, full_reason="explicit reindex request"
            )

    def restore_verified_artifact(
        self, repo_id: str, extracted: Path, *, expected_commit: str, expected_owner=None
    ) -> IndexSyncResult:
        """Admit an integrity/identity/signature-verified archive through generation publication."""
        repo = self.registry.get_repository(repo_id)
        if repo is None:
            raise KeyError(repo_id)
        refusal = self._disabled_refusal(repo)
        if refusal is not None:
            return refusal
        if expected_owner is None:
            expected_owner = repo
        database = extracted / "current.db"
        if not database.is_file():
            raise ValueError("Artifact has no portable current.db generation")
        # A degraded generation must never be published from an artifact; this
        # version refuses to upload one, so a marker means another writer
        # (#117 review). Refused before any generation mutation is admitted.
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            if read_grammar_degradation(source):
                raise ValueError(
                    "Artifact records degraded grammar coverage; build the index locally"
                )
        restored: Dict[str, Any] = {}

        def restore(ctx):
            if ctx.registry_entry.current_commit != expected_commit:
                raise ValueError("Artifact commit changed before staging")
            with closing(
                sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
            ) as source:
                version = source.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            if version is None or version > SQLiteStore.SCHEMA_VERSION:
                raise ValueError("Artifact SQLite schema is unsupported")
            if version < SQLiteStore.SCHEMA_VERSION:
                with tempfile.TemporaryDirectory(
                    prefix=".artifact-upgrade-", dir=Path(ctx.sqlite_store.db_path).parent
                ) as temporary:
                    upgraded = Path(temporary) / "current.db"
                    # No total ceiling (#112), so shutdown must be able to stop it.
                    SQLiteStore.snapshot_database(
                        database,
                        upgraded,
                        checkpoint=lambda: self._rebuild_checkpoint("artifact_upgrade"),
                        clock=_monotonic,
                    )
                    migrated = SQLiteStore(str(upgraded))
                    migrated.close()
                    restored["paths"] = self._artifact_file_paths(upgraded)
                    mappings = ctx.sqlite_store.import_artifact_rows(upgraded, ctx.workspace_root)
            else:
                restored["paths"] = self._artifact_file_paths(database)
                mappings = ctx.sqlite_store.import_artifact_rows(database, ctx.workspace_root)
            if mappings:
                self._restore_artifact_vectors(ctx, extracted, mappings)
            with ctx.sqlite_store._get_connection() as connection:
                count = connection.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            return UpdateResult(indexed=count)

        def verify(hashes: Dict[str, str], stored: Any) -> None:
            # The stage keeps the live generation's file rows, so completeness
            # is judged from the artifact's own file set: every committed file
            # the full walk would store must be in it. Path sets only, no
            # re-hashing (#117 review: an older uploader strips the marker).
            paths = restored.get("paths") or frozenset()
            missing = sum(1 for path in hashes if path not in paths and stored(path))
            if missing:
                raise ArtifactIncompleteError(
                    f"Artifact lacks {missing} committed file(s) this host indexes; "
                    "build the index locally"
                )

        with lock_registry.acquire(repo_id, repo_path=repo.path):
            return self._rebuild_repository_index_locked(
                repo_id,
                stage_operation=restore,
                replace_derived=True,
                expected_owner=expected_owner,
                verify_stage=verify,
            )

    @staticmethod
    def _artifact_file_paths(database: Path) -> frozenset:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            return frozenset(
                str(row[0])
                for row in source.execute(
                    "SELECT relative_path FROM files WHERE is_deleted = 0 OR is_deleted IS NULL"
                )
                if row[0]
            )

    def _restore_artifact_vectors(
        self, ctx: RepoContext, extracted: Path, mappings: List[Dict]
    ) -> None:
        from qdrant_client import models

        if getattr(self.dispatcher, "_semantic_enabled", False) is not True:
            raise RuntimeError("Semantic artifact restore requires its configured profile")
        metadata = json.loads((extracted / ".index_metadata.json").read_text(encoding="utf-8"))
        manifest = metadata.get("vector_export", {})
        if (
            manifest.get("format") != "semantic-vectors.v1"
            or manifest.get("file") != "semantic-vectors.jsonl"
        ):
            raise ValueError("Artifact vector format requires a new portable export")
        ids = {row["point_id"] for row in mappings}
        with ctx.sqlite_store._get_connection() as connection:
            chunk_paths = {
                row[0]: row[1]
                for row in connection.execute(
                    "SELECT c.chunk_id, f.relative_path FROM code_chunks c JOIN files f ON f.id=c.file_id"
                )
            }
        mapped_chunks: Dict[int | str | uuid.UUID, set[str]] = {}
        mapped_paths: Dict[int | str | uuid.UUID, set[str]] = {}
        for row in mappings:
            chunk_id = row["chunk_id"]
            relative = (
                chunk_id[: -len(":file-summary")]
                if chunk_id.endswith(":file-summary")
                else chunk_paths.get(chunk_id.split(":part:")[0])
            )
            if relative is None:
                raise ValueError("Artifact mapping has no source record")
            mapped_chunks.setdefault(row["point_id"], set()).add(chunk_id)
            mapped_paths.setdefault(row["point_id"], set()).add(relative)
        seen = set()
        assert self.dispatcher is not None
        assert self.dispatcher._semantic_registry is not None
        with self.dispatcher._semantic_registry.lease(ctx.repo_id, ctx=ctx) as indexer:
            profile = indexer.semantic_profile.profile_id
            record = metadata.get("semantic_profiles", {}).get(profile, {})
            if not record.get("attested") or any(
                row["profile_id"] != profile or row["collection"] != manifest.get("collection")
                for row in mappings
            ):
                raise ValueError("Artifact vectors lack an attested profile owner")
            indexer._prepare_for_writes()
            assert indexer._attestation is not None
            indexer._check_indexed_profile(indexer._attestation, record=record)
            batch: List[models.PointStruct] = []

            def flush():
                if not batch:
                    return
                result = indexer.qdrant.upsert(indexer.collection, batch, wait=True)
                if getattr(result, "status", None) not in {
                    "completed",
                    models.UpdateStatus.COMPLETED,
                }:
                    raise RuntimeError("Artifact vector upsert was not acknowledged")
                batch.clear()

            with (extracted / "semantic-vectors.jsonl").open(encoding="utf-8") as source:
                for line in source:
                    point = models.PointStruct.model_validate_json(line)
                    if point.id not in ids:
                        continue  # Locally retained imported rows take precedence.
                    if point.id in seen:
                        raise ValueError("Artifact contains duplicate vector identities")
                    if (
                        not isinstance(point.vector, list)
                        or len(point.vector) != indexer.embedding_dimension
                        or not all(
                            isinstance(value, (int, float)) and math.isfinite(value)
                            for value in point.vector
                        )
                    ):
                        raise ValueError("Artifact vector dimensions do not match provenance")
                    payload = dict(point.payload or {})
                    relative = payload.get("relative_path")
                    if (
                        not isinstance(relative, str)
                        or Path(relative).is_absolute()
                        or ".." in Path(relative).parts
                    ):
                        raise ValueError("Artifact vector source path is invalid")
                    if relative not in mapped_paths[point.id]:
                        raise ValueError("Artifact vector points at a different source file")
                    expected_chunks = mapped_chunks[point.id]
                    if (
                        payload.get("chunk_id") not in expected_chunks
                        and payload.get("source_chunk_id") not in expected_chunks
                    ):
                        raise ValueError(
                            "Artifact vector payload does not match its storage mapping"
                        )
                    payload["file"] = str(indexer.path_resolver.resolve_path(relative))
                    batch.append(
                        models.PointStruct(id=point.id, vector=point.vector, payload=payload)
                    )
                    seen.add(point.id)
                    if len(batch) == 256:
                        flush()
                flush()
            if seen != ids:
                raise ValueError("Artifact vector mappings are incomplete")
            with ctx.sqlite_store._get_connection() as connection:
                for row in mappings:
                    connection.execute(
                        "UPDATE semantic_points SET collection=? WHERE profile_id=? AND chunk_id=?",
                        (indexer.collection, profile, row["chunk_id"]),
                    )
                all_ids = [
                    row[0]
                    for row in connection.execute(
                        "SELECT DISTINCT point_id FROM semantic_points WHERE profile_id=?",
                        (profile,),
                    )
                ]
            indexer.write_collection_provenance(all_ids)

    def _rebuild_repository_index_locked(
        self,
        repo_id: str,
        *,
        changes: Optional[ChangeSet] = None,
        force_full: bool = False,
        stage_operation=None,
        replace_derived: bool = False,
        expected_registration_id: Optional[str] = None,
        require_auto_sync: bool = False,
        expected_owner=None,
        verify_stage=None,
        changes_commit: Optional[str] = None,
        full_reason: Optional[str] = None,
        text_only: bool = False,
        semantic_retry: bool = False,
        writes_vectors: bool = True,
    ) -> IndexSyncResult:
        """Build a sibling generation and publish it.

        When only semantic work fails, a full or incremental build still
        publishes its complete text, marked semantic-incomplete. A scoped
        update, or a build stopped by shutdown, is dropped instead and the
        published generation goes back into service. After any other failure the
        published generation stays in service too, if it was healthy before and
        its file is untouched, but the failure stays on record. ``text_only`` skips the
        semantic work of a build whose predecessor may have died doing it.
        ``semantic_retry`` marks a build with no text to index: unless it makes
        progress, whatever stops it, the published generation goes back into
        service. ``writes_vectors=False`` is for a scoped update without
        semantic work: it needs the vector store only if there are published
        vectors to carry over.
        """
        start_time = datetime.now()
        repo_info = self.registry.get_repository(repo_id)
        if repo_info is None:
            return IndexSyncResult(action="failed", commit="", error="Repository not found")
        if expected_owner is not None and (
            repo_info.registration_id != expected_owner.registration_id
            or repo_info.index_generation != expected_owner.index_generation
        ):
            return IndexSyncResult(action="refused", commit="", error="Artifact owner changed")
        if (
            expected_registration_id is not None
            and repo_info.registration_id != expected_registration_id
        ):
            return IndexSyncResult(
                action="refused", commit="", error="Repository registration changed"
            )
        if require_auto_sync and (not repo_info.auto_sync or not repo_info.active):
            return IndexSyncResult(action="refused", commit="", error="Automatic sync disabled")
        # Builds, scoped updates and restored artifacts all end up here.
        refusal = self._disabled_refusal(repo_info)
        if refusal is not None:
            return refusal

        git_state = self.registry.update_git_state(repo_id)
        current_commit = git_state.get("commit") if git_state else None
        current_branch = git_state.get("branch") if git_state else None
        if not current_commit:
            return IndexSyncResult(action="failed", commit="", error="Failed to get current commit")
        # A scoped callback cannot update unrelated files. Pin it to the
        # published provenance seen by the resolver, before fencing readers.
        # A verified artifact replaces all derived rows and has its own pin.
        scoped = stage_operation is not None and not replace_derived
        if scoped and (
            expected_owner is None
            or current_commit != expected_owner.last_indexed_commit
            or current_commit != repo_info.last_indexed_commit
            or not current_branch
            or current_branch != expected_owner.tracked_branch
            or current_branch != repo_info.tracked_branch
            or current_branch != expected_owner.last_indexed_branch
            or current_branch != repo_info.last_indexed_branch
        ):
            return IndexSyncResult(
                action="refused",
                commit=current_commit,
                code=_COMMIT_MOVED,
                error="Scoped update no longer matches the published branch and commit; sync first",
            )
        if changes is not None and changes_commit is not None and current_commit != changes_commit:
            # The change set brings the index to ``changes_commit`` only.
            # Publishing it under another HEAD would label stale rows as
            # current; the sync recomputes it instead (#145).
            logger.info(
                "HEAD of %s moved from %s to %s after its change set was computed; recomputing",
                repo_id,
                changes_commit[:12],
                current_commit[:12],
            )
            return IndexSyncResult(
                action="refused",
                commit=current_commit,
                code=_COMMIT_MOVED,
                error="HEAD moved after the change set was computed",
                duration_seconds=(datetime.now() - start_time).total_seconds(),
            )
        repo_info.current_commit = current_commit
        if current_branch:
            repo_info.current_branch = current_branch
        # Before the check of its health, so that a file which replaces it later,
        # or one that is not the published generation, is never vouched for.
        admitted_generation = repo_info.index_generation
        index_file = index_identity(repo_info.index_path, admitted_generation)
        readiness = ReadinessClassifier.classify_registered(repo_info)
        repo_path = Path(repo_info.path).resolve()
        source_unchanged = True
        if readiness.state in _RECOVERABLE_REBUILD_STATES:
            try:
                source_unchanged = self._git_source_unchanged(
                    repo_path, current_commit, current_branch, strict=True
                )
            except (subprocess.TimeoutExpired, RebuildShutdownRequested) as exc:
                # Nothing was admitted yet; report why without recording a
                # failed generation or a false STALE_COMMIT refusal (#112).
                detail = (
                    StagedRebuildError("Git source check exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS")
                    if isinstance(exc, subprocess.TimeoutExpired)
                    else exc
                )
                return IndexSyncResult(
                    action="failed",
                    commit=current_commit,
                    error=_format_rebuild_error(
                        detail, UpdateResult(), strip_prefixes=[str(repo_path)]
                    ),
                    duration_seconds=(datetime.now() - start_time).total_seconds(),
                )
        if not source_unchanged:
            readiness = replace(
                readiness,
                state=RepositoryReadinessState.STALE_COMMIT,
                remediation="Commit or discard tracked edits before rebuilding the index.",
            )
            return IndexSyncResult(
                action="refused",
                commit=current_commit,
                code=readiness.state.value,
                readiness=readiness.to_dict(),
                error=readiness.remediation,
            )
        if readiness.state not in _RECOVERABLE_REBUILD_STATES:
            return IndexSyncResult(
                action="refused",
                commit=current_commit,
                code=readiness.state.value,
                readiness=readiness.to_dict(),
                error=readiness.remediation,
                duration_seconds=(datetime.now() - start_time).total_seconds(),
            )

        active_path = Path(repo_info.index_path).resolve()
        index_root = Path(repo_info.index_location).resolve()
        generation = uuid.uuid4().hex
        generation_dir = index_root / "generations"
        generation_path = generation_dir / f"{generation}.db"
        stage_dir = None
        stage_store = None
        stage_ctx = None
        result = UpdateResult()
        indexed_before = repo_info.last_indexed_commit
        full_call_started = False
        full_call_completed = False
        mutation_admitted = False
        build_owner = None
        build_ended = False
        semantic_enabled = getattr(self.dispatcher, "_semantic_enabled", False) is True
        # Restores verify their vectors as part of the artifact: no partial result.
        semantic_optional = semantic_enabled and stage_operation is None
        # In these states the staged build never touches the published files.
        if readiness.state not in {
            RepositoryReadinessState.READY,
            RepositoryReadinessState.STALE_COMMIT,
        }:
            index_file = None
        published_intact = index_file is not None
        last_build = unpublished_build(
            repo_path,
            registration_id=repo_info.registration_id,
            published_generation=repo_info.index_generation,
        )
        # A build that does not publish passes both on: that semantic work never
        # finished, and that failure was never settled.
        risky_commit = risky_semantic_commit(last_build)
        after_failure = repo_info.staleness_reason == "partial_index_failure" or (
            repo_info.staleness_reason == "index_publication_pending"
            and (last_build or {}).get("after_failure") is True
        )

        def end_build(*, index_kept: bool, failed: bool) -> bool:
            """Say in the build record how it ended; the last call decides."""
            nonlocal build_ended
            if build_owner is None:
                return False
            build_ended = True
            return end_rebuild_owner(
                repo_path,
                build_owner["token"],
                index_kept=index_kept,
                semantic_commit=risky_commit,
                after_failure=failed,
            )

        def release_index(error: str) -> bool:
            """Put the untouched index back into service, without a gap for readers.

            The record vouches for it until the registry does. If this process
            is killed in between, the next one finds the same.
            """
            end_build(index_kept=True, failed=after_failure)
            released = self._release_generation(
                repo_info, index_file, error=error, after_failure=after_failure
            )
            # If somebody objected to the index meanwhile, nothing vouches for it.
            end_build(index_kept=released and after_failure, failed=after_failure)
            return released

        def index_untouched() -> bool:
            """Whether the admitted index file is still there and nobody objected."""
            current = self.registry.get_repository(repo_id)
            return (
                published_intact
                and getattr(current, "staleness_reason", None) == "index_publication_pending"
                and index_identity(repo_info.index_path, repo_info.index_generation) == index_file
            )

        def index_replaced() -> bool:
            """Whether the healthy index file that the build began with was replaced.

            Once this build has published, ``repo_info`` and the registry name the
            new index, and nothing is wrong with that one.
            """
            current = self.registry.get_repository(repo_id)
            if (
                current is None
                or not published_intact
                or current.index_generation != admitted_generation
            ):
                return False
            # A reader that noticed it has recorded this over the build's own fence.
            return (
                current.staleness_reason == "partial_index_failure"
                or index_identity(repo_info.index_path, repo_info.index_generation) != index_file
            )

        semantic_retry = semantic_retry and semantic_optional and published_intact
        semantic_problem: Optional[Dict[str, Any]] = None
        previous_marker = (
            self._published_semantic_incomplete(repo_info) if semantic_enabled else None
        )

        try:
            # Recorded before the fence goes up, so readers keep serving the
            # published generation for the whole build while this owner is
            # alive; cleared in ``finally`` (#145). If it cannot be written,
            # readers stay fail-closed exactly as before. If this process is
            # killed, the record says what the next build can rely on.
            build_owner = record_rebuild_owner(
                repo_path,
                registration_id=repo_info.registration_id,
                published_generation=repo_info.index_generation,
                target_commit=current_commit,
                semantic_commit=risky_commit,
                index_file=index_file,
                after_failure=after_failure,
            )
            if semantic_retry and build_owner is None:
                # Without the record readers could not use the index meanwhile.
                raise SemanticStageError("The rebuild owner record could not be written")
            self.registry.begin_generation_mutation(
                repo_id,
                expected_registration_id=repo_info.registration_id,
                expected_generation=repo_info.index_generation,
                **({"require_auto_sync": True} if require_auto_sync else {}),
            )
            mutation_admitted = True
            if changes is None and stage_operation is None:
                # Every full rebuild says why it was chosen (#145).
                logger.info(
                    "Full rebuild of %s at %s (indexed %s): %s",
                    repo_id,
                    current_commit[:12],
                    (indexed_before or "none")[:12],
                    full_reason or ("forced" if force_full else "full rebuild requested"),
                )
            if force_full:
                # Normally already fresh from the sync entry; resetting again
                # keeps a direct force-full caller from inheriting old fields.
                previous_reason = None
                try:
                    previous_reason = (self._read_force_full_exit_trace(repo_info) or {}).get(
                        "full_rebuild_reason"
                    )
                except OSError:
                    pass
                self._start_force_full_exit_trace(
                    repo_info,
                    self._force_full_started_trace(
                        current_commit,
                        indexed_before,
                        registration_id=self._trace_registration_id(repo_info),
                        reason=full_reason or previous_reason,
                    ),
                )
            generation_dir.mkdir(parents=True, exist_ok=True)
            stage_dir = Path(tempfile.mkdtemp(prefix=".current.db.staging-", dir=index_root))
            source_root = stage_dir / "source"
            source_root.mkdir()
            try:
                hashes = self._snapshot_committed_inputs(
                    repo_path,
                    current_commit,
                    source_root,
                    on_progress=self._make_snapshot_heartbeat(
                        repo_info if force_full else None,
                        stage="snapshot_inputs",
                        unit="blobs",
                    ),
                )
            except subprocess.TimeoutExpired as exc:
                raise StagedRebuildError(
                    "Committed input snapshot exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS"
                ) from exc
            if active_path.exists() and readiness.state != RepositoryReadinessState.CORRUPT_SQLITE:
                self._snapshot_active_generation(
                    active_path, generation_path, repo_info if force_full else None
                )
            stage_store = SQLiteStore(
                str(generation_path), path_resolver=PathResolver(repo_path, source_root=source_root)
            )
            from ..config.settings import get_settings, profile_off_reason

            settings = get_settings()
            # Resolve as `repository summarize` does, or this build drops its summaries.
            settings_unusable = False
            try:
                profile = settings.get_semantic_default_profile()
                if semantic_enabled:
                    settings.get_profile_summarization_config(profile)
            except Exception as exc:  # YAML errors and wrongly shaped files, too
                problem = self._semantic_settings_problem(settings, exc)
                if replace_derived and semantic_enabled:
                    raise
                published_profile = repo_info.index_profile or settings.semantic_default_profile
                if semantic_retry or (
                    semantic_enabled
                    and not semantic_optional
                    and (writes_vectors or self._has_vector_links(stage_store, published_profile))
                ):
                    # Publishing would only lose the vectors that still exist.
                    raise SemanticStageError(problem["error"], stage=problem["stage"]) from exc
                # The operator's log may show where the file is; the stored reason does not.
                shown = self._semantic_settings_problem(
                    settings, exc, file=os.environ.get("MCP_PROFILES_PATH")
                )
                logger.warning("%s. Continuing with text only.", shown["error"])
                profile = settings.semantic_default_profile
                if semantic_enabled:
                    settings_unusable = True
                    semantic_problem = problem
                    # The rows to keep or drop belong to the profile that wrote them.
                    profile = published_profile
            stage_info = replace(
                repo_info,
                index_path=generation_path,
                index_generation=generation,
                index_profile=profile,
                current_commit=current_commit,
                last_indexed_commit=current_commit,
                current_branch=current_branch,
                last_indexed_branch=current_branch,
                staleness_reason=None,
            )
            stage_ctx = RepoContext(
                repo_id=repo_id,
                sqlite_store=stage_store,
                workspace_root=source_root,
                tracked_branch=repo_info.tracked_branch or "",
                registry_entry=stage_info,
                staging=True,
                first_build=not indexed_before,
            )
            # The snapshot also contains policy files and unsupported languages.
            # Only keep rows the full walk would still admit on this host.
            is_excluded = build_walker_filter(source_root)
            # Files of a language whose extra is missing still belong in the index, like
            # those of a missing grammar: a build leaves the language out and says so, and
            # an update of other files keeps its rows (#233).
            published = self._source_paths(stage_store)
            admitted_hashes = {}
            for path, digest in hashes.items():
                if self._shutdown.is_set():
                    raise RebuildShutdownRequested("service shutdown requested during admission")
                reason = self._stage_admission_reason(repo_id, source_root, path, is_excluded)
                if reason == "unreadable":
                    raise StagedRebuildError("Committed input unreadable during admission")
                if reason == PLUGIN_MISSING_EXTRA and (not scoped or path in published):
                    reason = None
                if reason is None:
                    admitted_hashes[path] = digest
            # For example the sandbox switched on again, or a lower size limit. Nothing else
            # would name these files.
            dropped = sorted(published & (set(hashes) - set(admitted_hashes)))

            def stored(path: str) -> bool:
                return path in admitted_hashes

            prepared_sources = None
            if replace_derived or (changes is None and stage_operation is None):
                contract_getter = getattr(self.dispatcher, "get_semantic_summary_contract", None)
                if settings_unusable:
                    # The prompt in use is unknown. Keep the paid summaries: the next
                    # update with usable settings compares their prompt again.
                    contract = {
                        "profile_id": profile,
                        "prompt_fingerprint": self._latest_prompt_fingerprint(stage_store, profile),
                    }
                else:
                    contract = contract_getter(stage_ctx) if callable(contract_getter) else None
                prepared_sources = stage_store.prepare_generation(
                    admitted_hashes,
                    profile,
                    (
                        contract.get("prompt_fingerprint")
                        if contract and contract.get("profile_id") == profile
                        else None
                    ),
                )
            else:
                with stage_store._get_connection() as connection:
                    connection.execute("DELETE FROM query_cache")
                    connection.execute("DELETE FROM parse_cache")
            self._rebuild_checkpoint("stage_created")
            if settings_unusable:
                self._drop_vector_links(stage_store, profile)
                stage_ctx = replace(stage_ctx, text_only=True)
            elif not writes_vectors and not self._has_vector_links(stage_store, profile):
                stage_ctx = replace(stage_ctx, text_only=True)
            elif semantic_enabled:
                if not callable(getattr(self.dispatcher, "_semantic_lease", None)):
                    raise StagedRebuildError("Staged semantic integration unavailable")
                assert self.dispatcher is not None
                try:
                    if profile_off := profile_off_reason(
                        profile, settings.get_semantic_profiles_config().get(profile) or {}
                    ):
                        # Copying the vectors would ask the embedding model what it is.
                        raise SemanticStageError(profile_off, stage="settings")
                    if semantic_optional and text_only:
                        raise SemanticStageError(
                            "The previous update did not finish, so this one updated text only",
                            stage="interrupted",
                        )
                    if not replace_derived:  # The next build does not repeat a restore.
                        begin_semantic_work(repo_path)
                    self._copy_retained_vectors(repo_id, stage_ctx)
                    if not replace_derived:
                        # Prove the vector store opens before indexing relies on it.
                        with self.dispatcher._semantic_lease(stage_ctx):
                            pass
                except Exception as exc:
                    if self._shutdown.is_set():
                        raise RebuildShutdownRequested(
                            "service shutdown requested while copying vectors"
                        ) from exc
                    if replace_derived:
                        raise
                    problem = self._semantic_problem("vector_store", exc, repo_path)
                    if (
                        semantic_retry
                        and isinstance(exc, RetainedVectorsLost)
                        and self._stage_accepts_vectors(repo_id, stage_ctx)
                    ):
                        # Every retry would miss the same vectors again, so
                        # embed the files anew. Other errors may pass.
                        logger.warning(
                            "Stored vectors of %s are lost (%s); embedding all files again",
                            repo_id,
                            problem["error"],
                        )
                        self._drop_vector_links(stage_store, profile)
                        self._discard_unowned_vectors(repo_id, stage_ctx)
                    elif semantic_retry or not semantic_optional:
                        # Publishing would only lose the vectors that still exist.
                        error = problem["error"]
                        if not semantic_retry and isinstance(exc, RetainedVectorsLost):
                            # No gap is on record, so an ordinary sync would do nothing.
                            error = (
                                "The vector store no longer has this index's vectors. "
                                "`mcp-index repository sync --force-full` embeds all files again"
                            )
                        raise SemanticStageError(error, stage=problem["stage"]) from exc
                    else:
                        semantic_problem = problem
                        self._drop_vector_links(stage_store, profile)
                        stage_ctx = replace(stage_ctx, text_only=True)
                # The text comes next; a process killed there met no semantic work.
                end_semantic_work(repo_path, risky_commit)
            # Per-language degradation is opt-in for staged full and incremental
            # builds only; gateway and subdirectory stage operations stay fail-
            # closed. Availability is decided once, here (#117).
            grammar_availability = self._grammar_availability() if stage_operation is None else None

            def deferred(path: str) -> bool:
                return grammar_availability is not None and grammar_availability.defers(
                    get_language_by_extension(Path(path).suffix.lower())
                )

            if stage_operation is not None:
                try:
                    result = stage_operation(stage_ctx)
                except SemanticMutationIncomplete as exc:
                    if not semantic_enabled:
                        raise
                    raise SemanticStageError(str(exc)) from exc
                if verify_stage is not None:
                    verify_stage(hashes, stored)
                    # A verified complete restore replaces every derived row,
                    # so the live generation's marker must not carry over.
                    with stage_store._get_connection() as connection:
                        stage_store.set_grammar_degradation(connection, None)
            elif changes is None:
                full_call_started = True
                # The snapshot reaches the walk through the scope, also when it
                # is complete, so a grammar lost mid-build defers its language
                # (#117). With nothing lost the walk indexes exactly as before.
                if force_full:
                    callback = self._make_force_full_progress_callback(
                        repo_info=repo_info,
                        current_commit=current_commit,
                        indexed_commit_before=indexed_before,
                    )
                    with self._staged_grammar_scope(grammar_availability):
                        try:
                            value = self._full_index(repo_id, stage_ctx, progress_callback=callback)
                        except TypeError as exc:
                            if "progress_callback" not in str(exc):
                                raise
                            value = self._full_index(repo_id, stage_ctx)
                    result = self._normalize_update_result(value)
                else:
                    with self._staged_grammar_scope(grammar_availability):
                        value = self._full_index(repo_id, stage_ctx)
                    result = self._normalize_update_result(value)
                full_call_completed = True
            else:
                # Project Git changes onto the admitted snapshot and previously indexed rows.
                indexed = self._removable_source_paths(stage_store)
                admitted = ChangeSet(added=[], modified=[], deleted=[], renamed=[])
                not_admitted = 0
                # A shared row stays at its imported path. Remove the old source
                # separately, including the old side of a rename, then let the
                # normal walk index an admitted destination as an addition.
                drop_shared = set(changes.deleted) - indexed
                admitted.deleted = [path for path in changes.deleted if path in indexed]
                for path in changes.added + changes.modified:
                    if stored(path) and deferred(path):
                        # Its language is left out whole; any row of it is
                        # dropped before publish, as a full walk would (#117).
                        if path in indexed:
                            admitted.deleted.append(path)
                        else:
                            drop_shared.add(path)
                    elif stored(path):
                        (admitted.modified if path in indexed else admitted.added).append(path)
                    elif path in indexed:
                        admitted.deleted.append(path)
                    else:
                        drop_shared.add(path)
                        not_admitted += int(path in hashes)
                for old_path, new_path in changes.renamed:
                    if old_path not in indexed:
                        drop_shared.add(old_path)
                    new_stored = stored(new_path)
                    if new_stored and deferred(new_path):
                        if old_path in indexed:
                            admitted.deleted.append(old_path)
                    elif old_path in indexed and new_stored:
                        if new_path not in indexed and stage_store.get_file_by_path(
                            source_root / new_path
                        ):
                            # A retained destination already owns its file id.
                            admitted.deleted.append(old_path)
                            admitted.added.append(new_path)
                        else:
                            admitted.renamed.append((old_path, new_path))
                    elif old_path in indexed:
                        # Renamed to a path no plugin stores: drop the old row.
                        admitted.deleted.append(old_path)
                        not_admitted += int(new_path in hashes)
                    elif new_stored:
                        admitted.added.append(new_path)
                    elif new_path in hashes:
                        not_admitted += 1
                # Languages the previous generation left out whose grammars
                # load now: index every committed file of them (#117 repair).
                repaired = self._repairable_languages(stage_store, grammar_availability)
                # Also unchanged files that became readable, or stopped being so, since
                # that generation: a full walk would add or drop them too (#233).
                mismatched = {
                    path for path in hashes if not deferred(path)
                } & published.symmetric_difference(admitted_hashes)
                if added := mismatched - published:
                    # Not a new file that Git left out of the changes: that is refused below.
                    listing = self._run_git(
                        ["ls-tree", "-r", "-z", "--name-only", str(indexed_before)], repo_path
                    )
                    mismatched -= added - {os.fsdecode(name) for name in nul_fields(listing.stdout)}
                # And files that only older parser versions failed on (#208), or
                # whose symbols an older version may have stored wrongly or not at all (#218).
                retried = files_to_retry(stage_store.get_coverage_marker())
                if repaired or retried or mismatched:
                    queued = {*admitted.added, *admitted.modified, *admitted.deleted}
                    queued.update(new_path for _old, new_path in admitted.renamed)
                    for path in sorted(hashes):
                        if path in queued or not (
                            path in retried
                            or path in mismatched
                            or get_language_by_extension(Path(path).suffix.lower()) in repaired
                        ):
                            continue
                        if stored(path):
                            (admitted.modified if path in indexed else admitted.added).append(path)
                        elif path in indexed:
                            # No walk stores it any more. Keeping the row would
                            # ask for the same repair on every poll.
                            admitted.deleted.append(path)
                        else:
                            drop_shared.add(path)
                removed_shared = stage_store.clear_retained_sources(drop_shared)
                with self._staged_grammar_scope(grammar_availability):
                    result = self._incremental_index_update(repo_id, stage_ctx, admitted)
                result.deleted += removed_shared
                result.ignored += not_admitted
                if (
                    previous_marker
                    and semantic_optional
                    and not stage_ctx.text_only
                    and result.text_clean
                    and not self._shutdown.is_set()
                    # Nothing embedded and something failed: do not add more
                    # calls to a provider that looks down.
                    and (result.clean or (result.semantic or {}).get("semantic_indexed"))
                ):
                    attempted = set(admitted.added) | set(admitted.modified)
                    attempted.update(new_path for _old, new_path in admitted.renamed)
                    self._repair_missing_semantics(stage_ctx, profile, attempted, result)
            if not result.clean:
                if self._shutdown.is_set():
                    # The walk stopped because the service is shutting down:
                    # record it as abandoned, not as a real index failure
                    # (#116 re-check NIT 2).
                    raise RebuildShutdownRequested(
                        "service shutdown requested during the index walk"
                    )
                semantic_only = semantic_enabled and not replace_derived and result.text_clean
                if semantic_only and semantic_optional:
                    semantic_problem = self._semantic_problem_from_result(result, repo_path)
                elif semantic_only:
                    raise SemanticStageError("Semantic work did not complete")
                elif result.cancelled:
                    raise RebuildCancelled(UPDATE_CANCELLED)
                else:
                    raise StagedRebuildError(
                        "Staged full index did not complete cleanly"
                        if changes is None
                        else "Staged index update did not complete cleanly"
                    )
            tried_with = (stage_store.get_grammar_degradation() or {}).get("tried_with", ())
            degradation = None
            if grammar_availability is not None:
                degradation = self._apply_grammar_degradation(
                    stage_ctx,
                    stage_store,
                    admitted_hashes,
                    grammar_availability,
                    result,
                    incremental=changes is not None,
                    prepared_sources=prepared_sources,
                )
            elif scoped:
                # A scoped repair inherits the published coverage marker.
                degradation = stage_store.get_grammar_degradation()
            deferred_languages = set((degradation or {}).get("languages") or ())
            left_out = ""
            if deferred_languages:
                left_out = _left_out_notice((degradation or {})["languages"], admitted_hashes)
                admitted_hashes = {
                    path: digest
                    for path, digest in admitted_hashes.items()
                    if get_language_by_extension(Path(path).suffix.lower())
                    not in deferred_languages
                }
            if degradation and not admitted_hashes:
                # Decided from the admitted committed inputs, not from leftover
                # rows: retained history/document rows must not let a generation
                # with every source file deferred publish (#117 review).
                raise GrammarUnavailableRebuildError(degradation)
            # Files their plugin could not parse are published as plain text and
            # listed, unless one plugin has too many of them in the index (#208).
            parse_refusal = stage_store.parse_failure_refusal(first_build=stage_ctx.first_build)
            if parse_refusal:
                raise StagedRebuildError(parse_refusal)
            if unparsed := stage_store.record_parse_failures(tried_with):
                logger.warning(
                    "Publishing with degraded coverage: %d file(s) could not be parsed: %s",
                    len(unparsed),
                    shown_names(entry["path"] for entry in unparsed),
                )
            # prepare_generation keeps matching file hashes for summary reuse,
            # but clears derived rows. An incomplete walk cannot rely on those
            # copied hashes as evidence that it regenerated the source.
            if full_call_completed and result.indexed < len(admitted_hashes):
                raise StagedRebuildError("Full walk did not index every admitted source file")
            if semantic_enabled and not stage_ctx.text_only:
                if not replace_derived:
                    begin_semantic_work(repo_path)
                try:
                    if semantic_problem is not None:
                        self._discard_unowned_vectors(repo_id, stage_ctx)
                    self._finalize_staged_vectors(repo_id, stage_ctx)
                    if semantic_problem is not None and not self._semantics_missing(
                        stage_ctx, profile
                    ):
                        # A late timeout can still have stored everything.
                        semantic_problem = None
                except Exception as exc:
                    if self._shutdown.is_set():
                        raise RebuildShutdownRequested(
                            "service shutdown requested while verifying vectors"
                        ) from exc
                    if replace_derived:
                        raise
                    problem = self._semantic_problem("vector_verification", exc, repo_path)
                    if semantic_retry or not semantic_optional:
                        raise SemanticStageError(problem["error"], stage=problem["stage"]) from exc
                    semantic_problem = semantic_problem or problem
                    self._drop_vector_links(stage_store, profile)
            if semantic_optional:
                # The stage inherits the marker even when the published copy
                # could not be read. Clear it only once nothing is missing.
                inherited = previous_marker or stage_store.get_semantic_incomplete()
                if (
                    semantic_problem is None
                    and inherited
                    and self._semantics_missing(stage_ctx, profile)
                ):
                    semantic_problem = {
                        "stage": "incomplete",
                        "error": "Some files still lack summaries or vectors",
                    }
                if (
                    semantic_retry
                    and semantic_problem is not None
                    and not any(
                        (result.semantic or {}).get(key)
                        for key in ("semantic_indexed", "summaries_written")
                    )
                ):
                    raise SemanticStageError(
                        semantic_problem["error"], stage=semantic_problem["stage"]
                    )
                if semantic_problem is not None and risky_commit and stage_ctx.text_only:
                    semantic_problem = self._not_retried(semantic_problem)
                if semantic_problem is not None:
                    self._merge_semantic_result(
                        result,
                        {
                            "semantic_stage": semantic_problem["stage"],
                            "semantic_error": semantic_problem["error"],
                        },
                    )
                    logger.warning(
                        "Publishing current text of %s; semantic search is not ready (%s: %s)",
                        repo_id,
                        semantic_problem["stage"],
                        semantic_problem["error"],
                    )
                stage_store.set_semantic_incomplete(semantic_problem)
            elif previous_marker and not self._semantics_missing(stage_ctx, profile):
                # A scoped update or a restored artifact filled the gap.
                stage_store.set_semantic_incomplete(None)
            elif risky_commit and (marker := stage_store.get_semantic_incomplete()):
                stage_store.set_semantic_incomplete(self._not_retried(marker))
            stage_store.rebuild_generation_indexes(admitted_hashes=admitted_hashes)
            # Parser inputs are disposable; all published paths remain canonical.
            with stage_store._get_connection() as connection:
                for file_id, path in connection.execute("SELECT id, path FROM files").fetchall():
                    source = Path(path)
                    if source.is_relative_to(source_root):
                        canonical = str(repo_path / source.relative_to(source_root))
                        connection.execute(
                            "UPDATE files SET path=? WHERE id=?", (canonical, file_id)
                        )
                stage_store._set_config(
                    connection, "index_generation", generation, "Durable generation"
                )
            if not self._index_path_has_durable_rows(stage_store, admitted_hashes):
                if degradation:
                    raise GrammarUnavailableRebuildError(degradation)
                raise StagedRebuildError("Staged index has no durable rows")

            self._rebuild_checkpoint("before_replacement")
            quarantine = readiness.state in _QUARANTINE_REBUILD_STATES
            # A served (ready or stale) live generation keeps its handles until
            # the publish swap, so queries admitted during the build finish on
            # it; a quarantined one is released before its bytes move (#145).
            self._release_runtime_handles(repo_id, repo_info, stage_ctx, live=quarantine)
            stage_store = None
            previous_owner = replace(repo_info)
            quarantine_path = None
            if quarantine:
                quarantine_path = self._quarantine_active_index(active_path, readiness.state)
            self._fsync_generation(generation_path)
            self._rebuild_checkpoint("after_replacement")
            self._rebuild_checkpoint("before_provenance")
            try:
                unchanged = self._git_source_unchanged(
                    repo_path, current_commit, current_branch, strict=True
                )
            except subprocess.TimeoutExpired as exc:
                raise StagedRebuildError(
                    "Git source check exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS"
                ) from exc
            if not unchanged:
                raise StagedRebuildError("Repository changed while the generation was building")
            # Last shutdown check: only the registry publish write itself remains.
            self._rebuild_checkpoint("before_publish")
            self.registry.publish_generation(
                repo_id,
                generation=generation,
                index_path=generation_path,
                commit=current_commit,
                branch=current_branch or repo_info.tracked_branch,
                profile=profile,
                expected_registration_id=repo_info.registration_id,
                expected_generation=repo_info.index_generation,
            )
            repo_info.index_path = generation_path
            repo_info.index_generation = generation
            repo_info.index_profile = profile
            repo_info.last_indexed_commit = current_commit
            repo_info.last_indexed_branch = current_branch
            repo_info.staleness_reason = None
            if left_out and not scoped:
                logger.warning(left_out)
            if dropped and not scoped:
                logger.warning(
                    "%d file(s) left the index, because the current settings exclude them "
                    "or no plugin reads them: %s",
                    len(dropped),
                    shown_names(dropped),
                )
            ReadinessClassifier.clear_index_inspection_cache()
            if not quarantine:
                self._release_superseded_live_handles(repo_id, previous_owner)
            self._prune_superseded_generations(
                generation_dir,
                live_generation=generation,
                previous_index_path=active_path,
            )
            if force_full:
                try:
                    self._write_force_full_exit_trace(
                        repo_info,
                        {
                            **(result.semantic or {}),
                            "status": "completed",
                            "stage": "force_full_completed",
                            "stage_family": "final_closeout",
                            "in_flight_path": None,
                            "blocker_source": (
                                self._trace_blocker_source(result)
                                if semantic_problem
                                else "final_closeout"
                            ),
                        },
                    )
                except Exception as exc:
                    logger.warning(
                        "Published generation trace unavailable (%s)", type(exc).__name__
                    )
            published_marker = self._read_generation_degradation(generation_path)
            return IndexSyncResult(
                action="full_index" if changes is None else "incremental_update",
                commit=current_commit,
                files_processed=result.files_processed,
                readiness={
                    "index_generation": generation,
                    "index_path": str(generation_path),
                    "previous_state": readiness.state.value,
                    "quarantine_path": str(quarantine_path) if quarantine_path else None,
                    "coverage": coverage_from_marker(published_marker, repo_path),
                    **({"semantic_incomplete": semantic_problem} if semantic_problem else {}),
                },
                semantic_incomplete=semantic_problem,
                semantic=result.semantic,
                duration_seconds=(datetime.now() - start_time).total_seconds(),
                degraded_languages=(
                    (published_marker.get("languages") or None) if published_marker else None
                ),
            )
        except Exception as exc:
            error = _format_rebuild_error(
                exc,
                result,
                strip_prefixes=[
                    str(prefix)
                    for prefix in (stage_dir / "source" if stage_dir else None, repo_path)
                    if prefix is not None
                ],
            )
            failure_recorded = False
            failed_database_retained = False
            failed_history_recorded = False
            previous_generation_serving = False
            if not mutation_admitted:
                # Our record took the place of one that the index may still need.
                end_build(
                    index_kept=published_intact and bool(repo_info.staleness_reason),
                    failed=after_failure,
                )
            else:
                untouched = index_untouched()
                # Text work did not fail and nothing touched the published
                # generation, so put it back into service as it was. An archive
                # that cannot be restored says nothing about that generation.
                if untouched and (
                    replace_derived
                    or semantic_retry
                    or isinstance(exc, SemanticStageError)
                    or isinstance(exc, RebuildShutdownRequested)
                ):
                    # If not, someone else has recorded a reason to refuse it.
                    untouched = previous_generation_serving = release_index(error)
                if not previous_generation_serving:
                    # The failure stays recorded, so nothing repeats this build
                    # at once, but it does not take the untouched index out of
                    # service.
                    if index_replaced():
                        error = f"{INDEX_FILE_REPLACED}. The update ended with: {error}"
                    index_kept = end_build(index_kept=untouched, failed=True)
                    failure_recorded = self.registry.fail_generation_mutation(
                        repo_id,
                        error=error,
                        expected_registration_id=repo_info.registration_id,
                        expected_generation=repo_info.index_generation,
                    )
                    previous_generation_serving = failure_recorded and index_kept
                if failure_recorded:
                    self.failed_builds[repo_id] = (repo_info.registration_id, current_commit)
                if generation_path.exists():
                    # Keep the newest failed generation as evidence; older
                    # recorded failures are removed (#114 review N6).
                    self._prune_superseded_generations(generation_dir, failed_generation=generation)
                    if not failure_recorded and not previous_generation_serving:
                        failed_database_retained = generation_path.is_file()
                        try:
                            history = _read_generation_history(
                                generation_dir / _GENERATION_HISTORY_FILE
                            )
                            failed_history_recorded = (
                                history.get(generation, {}).get("state") == "failed"
                            )
                        except Exception as history_error:
                            logger.warning(
                                "Failed generation history inspection skipped (%s)",
                                type(history_error).__name__,
                            )
            if force_full and full_call_started and not full_call_completed:
                raise
            if force_full:
                self._write_force_full_exit_trace(
                    repo_info,
                    {
                        **(result.semantic or {}),
                        **(result.low_level or {}),
                        "status": "completed",
                        "stage": "force_full_failed",
                        "stage_family": "final_closeout",
                        "blocker_source": self._trace_blocker_source(result),
                        "runtime_restore_performed": False,
                        "runtime_restore_declined_reason": "old_generation_retained",
                    },
                )
            semantic_failure = (
                {"stage": exc.stage, "error": _safe_error_text(exc, [str(repo_path)])}
                if isinstance(exc, SemanticStageError)
                and (previous_generation_serving or not mutation_admitted)
                else None
            )
            if semantic_retry and semantic_failure:
                # The text was and still is current; only the retry got nowhere.
                return IndexSyncResult(
                    action="up_to_date",
                    commit=current_commit,
                    semantic=result.semantic,
                    duration_seconds=(datetime.now() - start_time).total_seconds(),
                    semantic_incomplete=semantic_failure,
                    previous_generation_serving=True,
                )
            return IndexSyncResult(
                action="failed",
                commit=current_commit,
                error=error,
                files_processed=result.files_processed,
                readiness=(
                    self._kept_index_readiness(repo_id) if previous_generation_serving else None
                ),
                semantic=result.semantic,
                duration_seconds=(datetime.now() - start_time).total_seconds(),
                code=exc.code if isinstance(exc, StagedRebuildError) else None,
                failure_recorded=failure_recorded,
                previous_generation_serving=previous_generation_serving,
                semantic_incomplete=semantic_failure,
                failed_database_retained=failed_database_retained,
                failed_history_recorded=failed_history_recorded,
            )
        except (KeyboardInterrupt, SystemExit) as exc:
            # Ctrl+C is a shutdown request. The owner record is about to go,
            # and without it readers would refuse the untouched generation.
            interrupted = f"The update was interrupted ({type(exc).__name__})"
            if mutation_admitted and index_untouched():
                release_index(interrupted)
            else:
                end_build(index_kept=False, failed=after_failure)
                if mutation_admitted and index_replaced():
                    self.registry.fail_generation_mutation(
                        repo_id,
                        error=f"{INDEX_FILE_REPLACED}. {interrupted}",
                        expected_registration_id=repo_info.registration_id,
                        expected_generation=repo_info.index_generation,
                    )
            raise
        finally:
            if force_full:
                self._finalize_running_force_full_trace_as_interrupted(
                    repo_info=repo_info,
                    current_commit=current_commit,
                    indexed_commit_before=indexed_before,
                )
            if stage_store is not None:
                try:
                    self._release_runtime_handles(repo_id, repo_info, stage_ctx)
                except Exception as exc:
                    logger.warning(
                        "Failed-stage retirement remains pending: %s", type(exc).__name__
                    )
                finally:
                    stage_store.close()
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
            if build_owner is not None and not build_ended:
                clear_rebuild_owner(repo_path, build_owner["token"])
            if mutation_admitted:
                release_rebuild_memory(repo_id)

    def _kept_index_readiness(self, repo_id: str) -> Optional[Dict[str, Any]]:
        """Whether the index that a failed build left alone is in service now."""
        current = self.registry.get_repository(repo_id)
        if current is None:
            return None
        with fresh_readiness():
            return ReadinessClassifier.classify_registered(current).to_dict()

    def _release_generation(
        self,
        repo_info: Any,
        index_file: Optional[int],
        *,
        error: str,
        after_failure: bool = False,
    ) -> bool:
        """Put the published index back into service if it still is ``index_file``.

        The last look has to come after the registry's write: before it, the file
        could still change unnoticed. An untouched index is served throughout.
        """
        owner: Dict[str, Any] = {
            "expected_registration_id": repo_info.registration_id,
            "expected_generation": repo_info.index_generation,
        }
        if not self.registry.release_generation_mutation(
            repo_info.repository_id,
            error=error,
            after_failure=after_failure,
            **owner,
        ):
            return False
        if index_identity(repo_info.index_path, repo_info.index_generation) == index_file:
            return True
        self.registry.fail_generation_mutation(
            repo_info.repository_id,
            error=INDEX_FILE_REPLACED,
            **owner,
        )
        return False

    @staticmethod
    def _removable_source_paths(store: SQLiteStore) -> set[str]:
        """Never hard-delete or move a file owning imported history or documents."""
        with store._get_connection() as connection:
            return {
                row[0]
                for row in connection.execute(
                    """SELECT relative_path FROM files
                       WHERE COALESCE(is_deleted, 0) = 0 AND id NOT IN (
                           SELECT file_id FROM code_chunks WHERE file_id IS NOT NULL
                           AND (chunk_type = ? OR chunk_id LIKE 'history:%')
                       )""",
                    (PRESERVED_CHUNK_TYPE,),
                )
            }

    @staticmethod
    def _source_paths(store: SQLiteStore) -> set[str]:
        """Files whose own text is in the index, not only imported history or documents."""
        with store._get_connection() as connection:
            owners = store.source_inventory(connection, verify_ordinary=False)
        return {owner.relative_path for owner in owners.values() if owner.has_source}

    def _grammar_availability(self) -> Optional[grammar_cache.GrammarAvailability]:
        """Snapshot which languages cannot be parsed now, once per build.

        Returns None, which keeps the fail-closed behaviour, when the check
        itself fails (Consiliency/Code-Index-MCP#117).
        """
        try:
            return grammar_cache.snapshot_availability(refresh=True)
        except Exception as exc:  # noqa: BLE001 - no opt-in without a snapshot
            logger.warning("Grammar availability check failed (%s)", type(exc).__name__)
            return None

    def _apply_grammar_degradation(
        self,
        ctx: RepoContext,
        store: SQLiteStore,
        admitted_hashes: Dict[str, str],
        availability: grammar_cache.GrammarAvailability,
        result: UpdateResult,
        *,
        incremental: bool = False,
        prepared_sources: Optional[set[int]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Leave degraded languages out of the stage whole and record them.

        Every stored row of a language whose grammar or extra is unavailable (copied
        forward from the previous generation, or chunkless after
        ``prepare_generation``) is removed through ``dispatcher.remove_file``,
        so FTS rows and vectors go too. The marker lists each language with
        at least one admitted committed file, counted from the committed
        inputs exactly as a full walk would, so full and incremental builds
        record the same coverage (#111, #117). Returns the marker, or None
        when coverage is complete (the marker is then cleared).
        """
        candidates = set(availability.unavailable) | set(result.degraded_languages)
        existing = store.get_grammar_degradation()
        if not candidates and existing is None:
            return None  # complete coverage, nothing to clear
        counts: Dict[str, int] = {}
        if candidates:
            for path in admitted_hashes:
                language = get_language_by_extension(Path(path).suffix.lower())
                if language in candidates:
                    counts[language] = counts.get(language, 0) + 1
            for language, entry in result.degraded_languages.items():
                if not counts.get(language) and entry.get("files"):
                    counts[language] = int(entry["files"])
            affected = store.stored_paths_for_languages(candidates)
            sources = self._removable_source_paths(store) if affected else set()
            store.clear_retained_sources(set(affected) - sources, prepared_sources=prepared_sources)
            for relative in affected:
                if relative not in sources:
                    continue
                if self.dispatcher is None:
                    raise StagedRebuildError("No dispatcher available to drop degraded rows")
                full_path = ctx.workspace_root / relative
                mutation = self._coerce_index_result(
                    self.dispatcher.remove_file(ctx, full_path), path=full_path
                )
                self._merge_semantic_result(result, mutation.semantic)
                if mutation.status not in {IndexResultStatus.DELETED, IndexResultStatus.NOT_FOUND}:
                    raise StagedRebuildError(
                        "Could not drop the stored rows of a language whose grammar is unavailable"
                    )
        languages: Dict[str, Dict[str, Any]] = {}
        for language, count in sorted(counts.items()):
            if count <= 0:
                continue
            grammars = set(availability.missing(language))
            grammars.update(result.degraded_languages.get(language, {}).get("grammars", ()))
            languages[language] = {"grammars": sorted(grammars), "deferred_files": count}
        marker = {"version": 1, "languages": languages} if languages else None
        if incremental and existing and existing.get("unreadable"):
            # Which languages an unreadable marker left out is unknown, so
            # only a full rebuild may replace it.
            return existing
        with store._get_connection() as connection:
            store.set_grammar_degradation(connection, marker)
        return marker

    @staticmethod
    def _repairable_languages(
        store: SQLiteStore, availability: Optional[grammar_cache.GrammarAvailability]
    ) -> frozenset:
        """Languages the stage's marker left out whose grammars now load."""
        if availability is None:
            return frozenset()
        marker = store.get_grammar_degradation()
        if not marker or marker.get("unreadable"):
            return frozenset()
        return frozenset(
            language for language in marker["languages"] if not availability.defers(language)
        )

    def recoverable_degraded_languages(self, repo_info: Any) -> frozenset:
        """Left-out languages of the published generation whose grammars load now.

        Cheap when coverage is complete (a cached marker read); re-reads the
        grammar cache only for a degraded generation, so a prefetch after
        startup is picked up. Includes the languages of files that only other
        parser versions failed on (#208), or whose symbol names are old (#218),
        but not after a failed build: then the caller waits between its tries.
        """
        failed = getattr(repo_info, "staleness_reason", None)
        if repo_info is None or failed not in (None, "", "partial_index_failure"):
            return frozenset()
        index_path = getattr(repo_info, "index_path", None)
        marker = published_grammar_degradation(Path(index_path)) if index_path else None
        if not marker or marker.get("unreadable"):
            return frozenset()
        retried = frozenset() if failed else frozenset(files_to_retry(marker).values())
        languages = list(marker["languages"])
        if not languages:
            return retried
        try:
            missing = grammar_cache.unavailable_languages(languages, refresh=True)
        except Exception as exc:  # noqa: BLE001 - never repair on a failed check
            logger.warning("Grammar availability check failed (%s)", type(exc).__name__)
            return frozenset()
        return retried | {language for language in languages if language not in missing}

    def semantic_retry_wanted(self, repo_info: Any) -> bool:
        """Whether semantic work of a usable index may be retried automatically.

        Not after a build that ended its process: the same work could end this
        one too. The dead build's record says so, also after a restart, until
        an operator's sync or the next commit replaces the generation. Nor after
        the summary budget ran out: that is a chosen limit on paid work, not a
        fault that may pass.
        """
        if getattr(self.dispatcher, "_semantic_enabled", False) is not True:
            return False
        if repo_info.staleness_reason:
            return False  # Its sync could be a full rebuild.
        problem = self._published_semantic_incomplete(repo_info)
        return (
            problem is not None
            and problem.get("stage") != "interrupted"
            and "SEMANTIC_SUMMARY_PASS_BUDGET" not in str(problem.get("error"))
            and risky_semantic_commit(
                unpublished_build(
                    Path(repo_info.path),
                    registration_id=repo_info.registration_id,
                    published_generation=repo_info.index_generation,
                )
            )
            is None
        )

    @staticmethod
    def _read_generation_degradation(path: Path) -> Optional[Dict[str, Any]]:
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                return read_grammar_degradation(conn)
        except sqlite3.Error, OSError:
            return None

    def _prune_superseded_generations(
        self,
        generation_dir: Path,
        *,
        live_generation: Optional[str] = None,
        previous_index_path: Optional[Path] = None,
        failed_generation: Optional[str] = None,
    ) -> List[str]:
        """Record a publication or failure and bound recorded generations (#114).

        Only generations this code recorded (in ``generation-history.json``) as
        published and since superseded, or as failed, can be removed. Unknown
        generations (pre-upgrade, or anything after a lost history file) are
        never touched. Always kept: the live generation, any generation a
        registry entry references, pinned generations (``<id>.keep``), the
        ``MCP_INDEX_GENERATION_RETENTION`` most recently live previous
        generations, the newest failed generation, and any generation an active
        reader may still hold. Quarantine copies are outside the scan. Pruning
        never fails the caller.
        """
        try:
            return self._prune_superseded_generations_unchecked(
                generation_dir,
                live_generation=live_generation,
                previous_index_path=previous_index_path,
                failed_generation=failed_generation,
            )
        except Exception as exc:
            logger.warning("Generation retention skipped: %s", type(exc).__name__)
            return []

    def _prune_superseded_generations_unchecked(
        self,
        generation_dir: Path,
        *,
        live_generation: Optional[str],
        previous_index_path: Optional[Path],
        failed_generation: Optional[str],
    ) -> List[str]:
        retention = get_index_generation_retention()
        generation_dir = generation_dir.resolve()
        history_path = generation_dir / _GENERATION_HISTORY_FILE
        history = _read_generation_history(history_path)
        now = time.time()

        if live_generation is not None:
            if previous_index_path is not None:
                previous = Path(previous_index_path)
                entry = history.get(previous.stem)
                if (
                    entry is not None
                    and entry["state"] == "published"
                    and previous.parent.resolve(strict=False) == generation_dir
                ):
                    # It was live until this publication superseded it.
                    entry["last_live_at"] = now
            history[live_generation] = {
                "state": "published",
                "recorded_at": now,
                "last_live_at": now,
            }
        if failed_generation is not None:
            history[failed_generation] = {
                "state": "failed",
                "recorded_at": now,
                "last_live_at": None,
            }

        present = {
            path.stem: path
            for path in generation_dir.glob("*.db")
            if path.is_file() and _is_generation_id(path.stem)
        }
        # Recorded generations whose files are gone no longer need an entry.
        history = {key: value for key, value in history.items() if key in present}

        protected = {live_generation} if live_generation else set()
        for repo in self.registry.get_all_repositories().values():
            index_path = getattr(repo, "index_path", None)
            if index_path and Path(index_path).parent.resolve(strict=False) == generation_dir:
                protected.add(Path(index_path).stem)
        protected |= {
            key for key in present if (generation_dir / f"{key}{_GENERATION_PIN_SUFFIX}").exists()
        }

        superseded = sorted(
            (
                key
                for key, entry in history.items()
                if entry["state"] == "published" and key not in protected
            ),
            key=lambda key: history[key]["last_live_at"] or history[key]["recorded_at"],
            reverse=True,
        )
        failed = sorted(
            (key for key, entry in history.items() if entry["state"] == "failed"),
            key=lambda key: history[key]["recorded_at"],
            reverse=True,
        )
        keep = protected | set(superseded[:retention]) | set(failed[:_FAILED_GENERATION_RETENTION])
        candidates = [present[key] for key in sorted(history) if key not in keep]
        held = _generations_held_open(candidates) if candidates else set()

        pruned: List[str] = []
        reclaimed = 0
        for database in candidates:
            if database in held:
                logger.info("Superseded generation still open; kept: %s", database.name)
                continue
            _record_retired_vector_namespaces(database)
            freed = _remove_generation_files(database)
            if freed is None:
                continue
            pruned.append(database.stem)
            history.pop(database.stem, None)
            reclaimed += freed

        _write_generation_history(history_path, history)
        if pruned:
            logger.info(
                "Pruned %d superseded index generation(s), reclaimed %d bytes; kept live "
                "plus up to %d previous generation(s)",
                len(pruned),
                reclaimed,
                retention,
            )
        return pruned

    def _run_git(
        self,
        args: List[str],
        cwd: Path,
        *,
        stdout: Any = None,
        check: bool = True,
    ) -> "subprocess.CompletedProcess[bytes]":
        """Run one git command of a staged rebuild, honoring shutdown and its timeout.

        The timeout is ``MCP_INDEX_GIT_TIMEOUT_SECONDS``. Output is polled every
        :data:`_GIT_POLL_SECONDS`, so a shutdown request kills git and raises
        :class:`RebuildShutdownRequested` promptly; exceeding the timeout kills
        git and raises :class:`subprocess.TimeoutExpired`. Output is bytes.

        Git runs in its own process group, and stopping it kills the whole
        group, so helpers it spawned (transport, promisor fetch) die with it.
        Reaping is bounded by :data:`_GIT_REAP_SECONDS`: a descendant that
        left the group and still holds the pipes is abandoned, not waited for.
        """
        timeout = get_index_git_timeout_seconds()
        command = ["git", *args]
        isolation: Dict[str, Any] = (
            {"start_new_session": True}
            if not _WINDOWS
            else {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        )
        process = subprocess.Popen(
            command,
            cwd=cwd,
            stdout=subprocess.PIPE if stdout is None else stdout,
            stderr=subprocess.PIPE,
            **isolation,
        )
        deadline = _monotonic() + timeout
        try:
            while True:
                try:
                    output, errors = process.communicate(timeout=_GIT_POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    if self._shutdown.is_set():
                        raise RebuildShutdownRequested(
                            f"service shutdown requested during git {args[0]}"
                        ) from None
                    if _monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(command, timeout) from None
        except BaseException:
            self._stop_git(process, args[0])
            raise
        if check and process.returncode != 0:
            raise subprocess.CalledProcessError(process.returncode, command, output, errors)
        return subprocess.CompletedProcess(command, process.returncode, output, errors)

    @staticmethod
    def _stop_git(process: "subprocess.Popen[bytes]", name: str) -> None:
        """Kill git's process tree and reap it without waiting unboundedly.

        POSIX kills git's whole process group. Windows is best effort only:
        Windows is not a verified platform (docs/SUPPORT_MATRIX.md, "V13
        Verification Boundary"), so instead of a Job Object it tries
        ``taskkill /T /F`` for the tree and then kills git itself; a
        descendant that survives is covered by the bounded reap below.
        """
        if _WINDOWS:
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=_GIT_TASKKILL_SECONDS,
                    check=False,
                )
            except OSError, subprocess.SubprocessError:
                pass
            try:
                process.kill()
            except OSError:
                pass
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError, PermissionError:
                pass
            except OSError:
                process.kill()
        try:
            process.communicate(timeout=_GIT_REAP_SECONDS)
            return
        except subprocess.TimeoutExpired:
            pass
        # A descendant outside the group still holds the pipes: close our ends
        # so nothing blocks on them, reap the direct child, and move on.
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        try:
            process.wait(timeout=_GIT_REAP_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        logger.warning(
            "Stopped git %s did not release its output within %gs; abandoned it",
            name,
            _GIT_REAP_SECONDS,
        )

    def _git_source_unchanged(
        self,
        repo_path: Path,
        commit: str,
        branch: Optional[str],
        *,
        strict: bool = False,
    ) -> bool:
        """Whether HEAD, the branch and the tracked worktree still match ``commit``.

        A git failure means "changed". A git timeout or a shutdown request says
        nothing about the repository, so with ``strict`` they propagate as
        :class:`subprocess.TimeoutExpired` / :class:`RebuildShutdownRequested`
        instead of being reported as a change (#112). Without ``strict`` (the
        "is it already up to date?" probe) they are logged and answer "no".
        """
        try:
            head = self._run_git(["rev-parse", "HEAD"], repo_path).stdout.decode().strip()
            ref = (
                self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_path)
                .stdout.decode()
                .strip()
            )
            dirty = self._run_git(
                ["diff", "--quiet", "--no-ext-diff", "HEAD", "--"], repo_path, check=False
            ).returncode
            return head == commit and ref == branch and dirty == 0
        except subprocess.TimeoutExpired:
            if strict:
                raise
            logger.warning(
                "Git source check exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS (%ss)",
                get_index_git_timeout_seconds(),
            )
            return False
        except RebuildShutdownRequested:
            if strict:
                raise
            return False
        except OSError, subprocess.SubprocessError, UnicodeDecodeError:
            return False

    @staticmethod
    def _published_semantic_incomplete(repo_info: Any) -> Optional[Dict[str, Any]]:
        """The published generation's semantic-incomplete marker, if it has one."""
        index_path = getattr(repo_info, "index_path", None)
        return published_semantic_incomplete(Path(index_path)) if index_path else None

    @staticmethod
    def _semantic_problem(stage: str, exc: Exception, repo_path: Path) -> Dict[str, Any]:
        """Describe why semantic work stopped, without provider or store payloads."""
        # The indexer says so when the embedding side failed, not the store.
        stage = getattr(exc, "semantic_stage", stage)
        if isinstance(exc, _DESCRIBED_REBUILD_ERRORS):
            stage = exc.stage if isinstance(exc, SemanticStageError) else stage
            return {"stage": stage, "error": _safe_error_text(exc, [str(repo_path)])}
        if advice := mismatch_advice(exc):
            return {"stage": "embedding", "error": advice}
        what = "The embedding provider" if stage == "embedding" else "The vector store"
        return {"stage": stage, "error": f"{what} could not be used ({type(exc).__name__})"}

    @staticmethod
    def _semantic_settings_problem(
        settings: Any, exc: Exception, *, file: Optional[str] = None
    ) -> Dict[str, Any]:
        """Name the settings to check, the wrong one first.

        The error itself can quote them, so only its type is shown.
        """
        if settings.semantic_profiles_json:
            source = "SEMANTIC_PROFILES_JSON"
        elif os.environ.get("MCP_PROFILES_PATH"):
            source = file or "the file named by MCP_PROFILES_PATH"
        else:
            source = "code-index-mcp.profiles.yaml"
        settings_to_check = [source, "SEMANTIC_DEFAULT_PROFILE"]
        with suppress(Exception):  # If the profiles cannot be read, they are what is wrong.
            if settings.semantic_default_profile not in settings.get_semantic_profiles_config():
                settings_to_check.reverse()
        return {
            "stage": "settings",
            "error": (
                f"Semantic profile settings are unusable ({type(exc).__name__}); "
                f"check {' and '.join(settings_to_check)}"
            ),
        }

    @staticmethod
    def _not_retried(problem: Dict[str, Any]) -> Dict[str, Any]:
        """Name a gap so that no automatic retry repeats the work behind it.

        Publishing removes the build record. If that warned of semantic work
        this build did not do either, the published index has to pass it on.
        """
        if problem["stage"] == "interrupted":
            return problem
        return {
            "stage": "interrupted",
            "error": f"The previous update did not finish. {problem['error']}",
        }

    @staticmethod
    def _latest_prompt_fingerprint(store: SQLiteStore, profile: str) -> Optional[str]:
        """The prompt that most of the profile's stored summaries were written with."""
        from ..indexing.summarization import stored_prompt_fingerprint

        with store._get_connection() as connection:
            return stored_prompt_fingerprint(connection, profile)

    @staticmethod
    def _semantic_problem_from_result(result: UpdateResult, repo_path: Path) -> Dict[str, Any]:
        semantic = result.semantic or {}
        text = semantic.get("semantic_error") or "Semantic work did not complete"
        # File errors can name the disposable staging copy; keep only the
        # repository-relative part of such paths.
        text = re.sub(r"\S*/\.current\.db\.staging-[^/\s]+/source/", "", str(text))
        return {
            "stage": str(semantic.get("semantic_stage") or "failed"),
            "error": _safe_error_text(text, [str(repo_path)]),
        }

    @staticmethod
    def _has_vector_links(store: SQLiteStore, profile: str) -> bool:
        with store._get_connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM semantic_points WHERE profile_id=? LIMIT 1", (profile,)
            ).fetchone()
        return row is not None

    @staticmethod
    def _drop_vector_links(store: SQLiteStore, profile: str) -> None:
        """Forget staged vectors that cannot be trusted; a later update embeds them again."""
        with store._get_connection() as connection:
            connection.execute("DELETE FROM semantic_points WHERE profile_id=?", (profile,))

    def _paths_missing_semantics(
        self, ctx: RepoContext, profile: str
    ) -> Tuple[List[str], List[str]]:
        assert self.dispatcher is not None
        contract = self.dispatcher.get_semantic_summary_contract(ctx) or {}
        return ctx.sqlite_store.paths_missing_semantics(profile, contract.get("prompt_fingerprint"))

    def _semantics_missing(self, ctx: RepoContext, profile: str) -> bool:
        """Whether files lack summaries or vectors; True when that cannot be told."""
        try:
            return any(self._paths_missing_semantics(ctx, profile))
        except sqlite3.Error:
            raise
        except Exception as exc:
            logger.warning("Missing semantic work not listed (%s)", type(exc).__name__)
            return True

    def _stage_accepts_vectors(self, repo_id: str, ctx: RepoContext) -> bool:
        """Whether both the embedding provider and the vector store work right now."""
        assert self.dispatcher is not None
        assert self.dispatcher._semantic_registry is not None
        try:
            with self.dispatcher._semantic_registry.lease(repo_id, ctx=ctx) as staged:
                staged._prepare_for_writes()
                staged.qdrant.get_collections()
            return True
        except Exception:
            return False

    def _provider_embeds(self, ctx: RepoContext) -> bool:
        """Whether the embedding provider accepts a harmless text right now."""
        assert self.dispatcher is not None
        try:
            with self.dispatcher._semantic_lease(ctx) as staged:
                staged._embed_texts(["probe"])
            return True
        except Exception:
            return False

    def _repair_missing_semantics(
        self, ctx: RepoContext, profile: str, attempted: set, result: UpdateResult
    ) -> None:
        """Finish only the semantic work earlier generations left undone.

        Files that lack nothing but vectors go first, in small batches: each
        has its own deadline and its vectors persist. A failed batch is retried
        file by file, so a rejected file does not hold up the others. Several
        failures in a row look like an outage and end the repair. The last try
        before that comes from the other end of the list, so that rejected files
        next to each other do not stop it every time. If the provider then still
        embeds a word, the files were rejected and the repair goes on, a few
        times at most. Files without summaries form one batch, so the summary
        pass budget still limits spending.
        """
        assert self.dispatcher is not None
        try:
            vectors_only, no_summary = self._paths_missing_semantics(ctx, profile)
        except sqlite3.Error:
            raise
        except Exception as exc:
            result.errors.append(f"Missing semantic work not listed ({type(exc).__name__})")
            result.semantic_only_errors += 1
            return

        def pending(paths: List[str]) -> List[str]:
            return [
                path
                for path in paths
                if path not in attempted and (ctx.workspace_root / path).is_file()
            ]

        vectors_only, no_summary = pending(vectors_only), pending(no_summary)
        batches = deque(
            vectors_only[start : start + _SEMANTIC_REPAIR_BATCH]
            for start in range(0, len(vectors_only), _SEMANTIC_REPAIR_BATCH)
        )
        if no_summary:
            batches.append(no_summary)
        failures = extensions = 0
        from_end = False
        while batches:
            batch = batches.pop() if from_end else batches.popleft()
            if self._shutdown.is_set():
                # Not clean, so the marker cannot be cleared by accident.
                result.errors.append("Semantic repair stopped by shutdown")
                result.semantic_only_errors += 1
                return
            paths = [ctx.workspace_root / path for path in batch]
            with ctx.sqlite_store._get_connection() as connection:
                # Retained rows carry canonical paths; semantic work selects
                # by staged path. Publication restores the canonical ones.
                connection.executemany(
                    "UPDATE files SET path=? WHERE relative_path=?",
                    [(str(path), relative) for path, relative in zip(paths, batch)],
                )
            try:
                semantic = self.dispatcher.rebuild_semantic_for_paths(
                    ctx, paths, cancel_check=self._shutdown.is_set
                )
            except sqlite3.Error:
                raise
            except Exception as exc:
                semantic = {
                    "semantic_failed": len(batch),
                    "semantic_stage": getattr(exc, "semantic_stage", "failed"),
                    "semantic_error": mismatch_advice(exc)
                    or f"Semantic repair failed ({loggable_failure(exc)})",
                }
            if not (semantic.get("semantic_failed") or semantic.get("semantic_blocked")):
                self._merge_semantic_result(result, semantic)
                failures, from_end = 0, False
                continue
            # A batch that runs out of time reports nothing, not even the files it stored.
            missing, unsummarized = map(set, self._paths_missing_semantics(ctx, profile))
            stored = len(set(batch) - missing - unsummarized)
            semantic["semantic_indexed"] = max(semantic.get("semantic_indexed") or 0, stored)
            self._merge_semantic_result(result, semantic)
            if stored or semantic.get("summaries_written"):
                failures = 0  # It got somewhere, so this is no outage.
            # A timeout is slow to repeat, so two of them are already enough.
            cost = 2 if "timeout" in str(semantic.get("semantic_stage")) else 1
            failures += cost
            if (
                failures >= _SEMANTIC_REPAIR_FAILURES
                and cost == 1
                and (batches or len(batch) > 1)
                and extensions < _SEMANTIC_REPAIR_EXTENSIONS
                and self._provider_embeds(ctx)
            ):
                extensions += 1
                failures = 0
            from_end = failures + cost >= _SEMANTIC_REPAIR_FAILURES
            if len(batch) > 1 and batch is not no_summary and failures < _SEMANTIC_REPAIR_FAILURES:
                # One rejected file fails its whole batch: try the rest without it.
                batches.extendleft([path] for path in reversed(batch) if path in missing)
                continue
            result.errors.append("Unfinished semantic work was not repaired")
            result.semantic_only_errors += 1
            if failures >= _SEMANTIC_REPAIR_FAILURES:
                return

    def _discard_unowned_vectors(self, repo_id: str, ctx: RepoContext) -> None:
        """Remove staged points a failed file wrote before its links were stored."""
        assert self.dispatcher is not None
        assert self.dispatcher._semantic_registry is not None
        with self.dispatcher._semantic_registry.lease(repo_id, ctx=ctx) as staged:
            if not any(
                item.name == staged.collection
                for item in staged.qdrant.get_collections().collections
            ):
                return
            with ctx.sqlite_store._get_connection() as connection:
                owned = {
                    row[0]
                    for row in connection.execute(
                        "SELECT point_id FROM semantic_points WHERE profile_id=?",
                        (staged.semantic_profile.profile_id,),
                    )
                }
            owned.add(staged.PROVENANCE_POINT_ID)
            unowned: List[Any] = []
            offset = None
            while True:
                points, offset = staged.qdrant.scroll(
                    collection_name=staged.collection,
                    limit=1000,
                    offset=offset,
                    with_payload=False,
                    with_vectors=False,
                )
                unowned.extend(point.id for point in points if point.id not in owned)
                if offset is None:
                    break
            staged.delete_remote_points(unowned, collection=staged.collection)

    def _finalize_staged_vectors(self, repo_id: str, ctx: RepoContext) -> None:
        """Drain only this unpublished owner and verify its live point mappings."""
        from qdrant_client import models

        if not ctx.staging:
            raise RuntimeError("Vector publication requires an unpublished generation")
        assert self.dispatcher is not None
        assert self.dispatcher._semantic_registry is not None
        with self.dispatcher._semantic_registry.lease(repo_id, ctx=ctx) as staged:
            drained = ctx.sqlite_store.drain_pending_vector_deletions(
                lambda collection, ids: staged.delete_remote_points(ids, collection=collection),
                only_collection=staged.collection,
            )
            if drained["groups_failed"]:
                raise StagedRebuildError("Staged vector cleanup did not complete")
            with ctx.sqlite_store._get_connection() as connection:
                records = connection.execute(
                    "SELECT point_id, collection FROM semantic_points WHERE profile_id=?",
                    (staged.semantic_profile.profile_id,),
                ).fetchall()
            if records:
                record = staged._indexed_profile_record()
                if not record or not record.get("attested"):
                    raise StagedRebuildError("Staged vectors lack attested provenance")
            if any(row["collection"] != staged.collection for row in records):
                raise StagedRebuildError("Staged vectors belong to another generation")
            ids = list(dict.fromkeys(row["point_id"] for row in records))
            if not ids and not any(
                collection.name == staged.collection
                for collection in staged.qdrant.get_collections().collections
            ):
                return
            remote_count = staged.qdrant.count(
                collection_name=staged.collection,
                exact=True,
                count_filter=models.Filter(
                    must_not=[models.HasIdCondition(has_id=[staged.PROVENANCE_POINT_ID])]
                ),
            ).count
            if remote_count != len(ids):
                raise StagedRebuildError("Staged vector ownership is incomplete")
            relative_paths = set()
            complete_corpus = True
            for start in range(0, len(ids), 256):
                batch = ids[start : start + 256]
                points = staged.qdrant.retrieve(
                    staged.collection,
                    batch,
                    with_payload=True,
                    with_vectors=False,
                )
                if {point.id for point in points} != set(batch):
                    raise StagedRebuildError("Staged vector mappings are incomplete")
                for point in points:
                    relative_path = (point.payload or {}).get("relative_path")
                    if isinstance(relative_path, str) and relative_path:
                        relative_paths.add(relative_path)
                    else:
                        complete_corpus = False
            if ids:
                staged.write_collection_provenance(
                    ids,
                    corpus_sha256=(
                        staged._compute_corpus_sha256(relative_paths) if complete_corpus else None
                    ),
                )

    def _copy_retained_vectors(self, repo_id: str, ctx: RepoContext) -> None:
        """Copy attested retained points into the stage without mutating their owner."""
        from qdrant_client import models

        from ..config.settings import get_settings

        profile = get_settings().get_semantic_default_profile()
        with ctx.sqlite_store._get_connection() as connection:
            records = connection.execute(
                "SELECT chunk_id, point_id, collection FROM semantic_points WHERE profile_id=?",
                (profile,),
            ).fetchall()
        if not records:
            return
        assert self.dispatcher is not None
        registry = self.dispatcher._semantic_registry
        if registry is None:
            raise RuntimeError("Semantic generation owner is unavailable")
        # The copy may be the first borrower since process startup. Construct
        # the published owner with the same SQLite handle as concurrent readers.
        published = self._resolve_ctx(repo_id)
        if (
            published is None
            or published.staging
            or published.registry_entry.registration_id != ctx.registry_entry.registration_id
        ):
            raise RuntimeError("Retained vectors have no matching published registration")
        with registry.lease(repo_id, ctx=published) as original:
            with registry.lease(repo_id, ctx=ctx) as staged:
                if any(row["collection"] != original.collection for row in records):
                    # The name covers every semantic setting, so one of them changed.
                    raise RetainedVectorsUnmatched(
                        "The embedding model, another semantic profile setting or the vector "
                        "store address changed since the stored vectors were written. Undo the "
                        "change, or embed all files again with "
                        "`mcp-index repository sync --force-full`"
                    )
                collections = original.qdrant.get_collections().collections
                if all(entry.name != original.collection for entry in collections):
                    raise RetainedVectorsLost(
                        "The vector store no longer has the collection with this index's vectors. "
                        "The next `mcp-index repository sync` embeds all files again"
                    )
                attested = original._indexed_profile_record()
                if not attested or not attested.get("attested"):
                    raise RuntimeError("Retained vectors lack attested provenance")
                staged._prepare_for_writes()
                assert staged._attestation is not None
                original._check_indexed_profile(staged._attestation)
                for start in range(0, len(records), 256):
                    batch = records[start : start + 256]
                    ids = list(dict.fromkeys(row["point_id"] for row in batch))
                    points = original.qdrant.retrieve(
                        collection_name=original.collection,
                        ids=ids,
                        with_payload=True,
                        with_vectors=True,
                    )
                    if {point.id for point in points} != set(ids):
                        raise RetainedVectorsLost("Retained vector mappings are incomplete")
                    copied_points = []
                    for point in points:
                        if point.vector is None:
                            raise RetainedVectorsLost("Retained vector payload is missing")
                        copied_points.append(
                            models.PointStruct(
                                id=point.id,
                                vector=point.vector,
                                payload=point.payload,
                            )
                        )
                    acknowledged = staged.qdrant.upsert(
                        collection_name=staged.collection,
                        points=copied_points,
                        wait=True,
                    )
                    if acknowledged.status not in {"completed", models.UpdateStatus.COMPLETED}:
                        raise RuntimeError("Retained vector copy was not acknowledged")
                    with ctx.sqlite_store._get_connection() as connection:
                        connection.executemany(
                            "UPDATE semantic_points SET collection=? WHERE profile_id=? AND chunk_id=?",
                            [(staged.collection, profile, row["chunk_id"]) for row in batch],
                        )

    def _snapshot_committed_inputs(
        self,
        repo_path: Path,
        commit: str,
        destination: Path,
        *,
        on_progress: Optional[Any] = None,
    ) -> Dict[str, str]:
        from ..core.ignore_patterns import build_walker_filter, index_path_exclusion_reason
        from ..plugins.generic_treesitter_plugin import GenericTreeSitterPlugin

        self._rebuild_checkpoint("snapshot_inputs")
        listing = self._run_git(["ls-tree", "-r", "-l", "-z", commit], repo_path).stdout
        entries = []
        for record in nul_fields(listing):
            metadata, encoded_path = record.split(b"\t", 1)
            mode, kind, oid, size = metadata.split()
            relative = Path(os.fsdecode(encoded_path))
            if relative.is_absolute() or ".." in relative.parts:
                raise RuntimeError("Invalid committed source path")
            policy = relative.name == ".gitignore" or relative in {
                Path(".mcp-index-ignore"),
                Path(BOUNDED_PATH_POLICY),
            }
            if policy and mode not in {b"100644", b"100755"}:
                raise ValueError("Committed ignore policy must be a regular file")
            if kind != b"blob" or mode not in {b"100644", b"100755"}:
                continue
            if index_path_exclusion_reason(destination / relative, destination):
                continue
            bounded = GenericTreeSitterPlugin.uses_exact_bounded_json_path(
                relative
            ) or GenericTreeSitterPlugin.uses_exact_bounded_jsonl_path(relative)
            if int(size) > get_max_file_size_bytes() and not bounded:
                if policy:
                    raise ValueError("Committed ignore policy exceeds the input limit")
                continue
            entries.append((relative, oid.decode("ascii"), policy))

        hashes = {}
        copied = 0
        # Admission depends on the committed policies, so no total is reported
        # until they are loaded and the admitted count is exact.
        progress_total: Optional[int] = None

        def copy_blob(entry):
            nonlocal copied
            relative, oid, _policy = entry
            # Shutdown is honored between blobs, not only after the whole copy.
            self._rebuild_checkpoint("snapshot_inputs")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                self._run_git(["cat-file", "blob", oid], repo_path, stdout=output)

            def normalized_hash(encoding):
                digest = hashlib.sha256()
                with target.open("r", encoding=encoding, newline=None) as source:
                    for chunk in iter(lambda: source.read(8192), ""):
                        digest.update(chunk.encode("utf-8"))
                return digest.hexdigest()

            try:
                hashes[relative.as_posix()] = normalized_hash("utf-8")
            except UnicodeDecodeError:
                hashes[relative.as_posix()] = normalized_hash("latin-1")
            copied += 1
            if on_progress is not None and progress_total is not None:
                on_progress(copied, progress_total)

        # Load committed policies from parents first, before reading ordinary blobs.
        policies = sorted(
            (entry for entry in entries if entry[2]), key=lambda entry: len(entry[0].parts)
        )
        for entry in policies:
            if len(entry[0].parts) == 1 or not build_walker_filter(destination)(
                destination / entry[0]
            ):
                copy_blob(entry)
        excluded = build_walker_filter(destination)
        ordinary = [
            entry
            for entry in entries
            if entry[0].as_posix() not in hashes
            and not entry[2]
            and not excluded(destination / entry[0])
        ]
        progress_total = copied + len(ordinary)
        if on_progress is not None:
            on_progress(copied, progress_total)
        for entry in ordinary:
            copy_blob(entry)
        return hashes

    @staticmethod
    def _fsync_generation(database: Path) -> None:
        paths = [database]
        semantic = database.parent / (database.stem + ".semantic")
        directories = [database.parent, database.parent.parent]
        if semantic.exists():
            for root, _dirs, files in os.walk(semantic):
                directory = Path(root)
                directories.append(directory)
                paths.extend(directory / name for name in files)
        for path in paths:
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
        if os.name != "nt":
            for directory in sorted(
                set(directories), key=lambda path: len(path.parts), reverse=True
            ):
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

    def _make_snapshot_heartbeat(self, trace_repo_info: Any, *, stage: str, unit: str) -> Any:
        """Return a throttled ``(done, total)`` progress callback for a snapshot phase.

        It refreshes the force-full trace (when ``trace_repo_info`` is given)
        at most every :data:`_SNAPSHOT_TRACE_HEARTBEAT_SECONDS`, so status does
        not call a healthy slow copy stale, and logs progress at most every
        :data:`_SNAPSHOT_LOG_HEARTBEAT_SECONDS`.
        """
        state: Dict[str, Any] = {"trace": None, "log": _monotonic()}

        def heartbeat(done: int, total: int) -> None:
            now = _monotonic()
            if trace_repo_info is not None and (
                state["trace"] is None
                or done >= total  # always record completion
                or now - state["trace"] >= _SNAPSHOT_TRACE_HEARTBEAT_SECONDS
            ):
                state["trace"] = now
                timestamp = self._trace_timestamp()
                try:
                    self._write_force_full_exit_trace(
                        trace_repo_info,
                        {
                            "status": "running",
                            "stage": stage,
                            "stage_family": "lexical",
                            f"snapshot_{unit}_done": done,
                            f"snapshot_{unit}_total": total,
                            "last_progress_at": timestamp,
                        },
                    )
                except (OSError, ValueError) as exc:
                    logger.debug("Snapshot heartbeat trace unavailable (%s)", type(exc).__name__)
            if now - state["log"] >= _SNAPSHOT_LOG_HEARTBEAT_SECONDS:
                state["log"] = now
                logger.info("Staged rebuild %s progress: %d/%d %s", stage, done, total, unit)

        return heartbeat

    def _snapshot_active_generation(
        self, active_path: Path, generation_path: Path, trace_repo_info: Any
    ) -> None:
        """Copy the active database into the new generation (stall-bounded, #112)."""
        try:
            SQLiteStore.snapshot_database(
                active_path,
                generation_path,
                checkpoint=lambda: self._rebuild_checkpoint("snapshot_generation"),
                on_progress=self._make_snapshot_heartbeat(
                    trace_repo_info, stage="snapshot_generation", unit="pages"
                ),
                clock=_monotonic,
            )
        except SnapshotStalledError as exc:
            logger.error(
                "Staged rebuild stage snapshot_generation stalled at %d/%d pages "
                "(no progress for %gs; see MCP_INDEX_SNAPSHOT_STALL_SECONDS)",
                exc.pages_done,
                exc.pages_total,
                exc.stall_seconds,
            )
            raise

    def _rebuild_checkpoint(self, stage: str) -> None:
        """Failure-injection seam used by publication boundary tests.

        Every checkpoint precedes ``publish_generation``, so it is also where a
        rebuild honors :meth:`request_shutdown`.
        """
        self._hold_for_test(stage)
        if self._shutdown.is_set():
            raise RebuildShutdownRequested(f"service shutdown requested before {stage}")

    def _hold_for_test(self, stage: str) -> None:
        if os.environ.get(_REBUILD_HOLD_STAGE_ENV) != stage:
            return
        hold = os.environ.get(_REBUILD_HOLD_FILE_ENV)
        if not hold or not os.path.exists(hold):
            return
        Path(f"{hold}.held").write_text(f"{os.getpid()} {stage}\n", encoding="utf-8")
        while os.path.exists(hold) and not self._shutdown.wait(0.01):
            pass

    def _quarantine_active_index(
        self,
        active_path: Path,
        state: RepositoryReadinessState,
    ) -> Optional[Path]:
        if not active_path.exists():
            return None
        quarantine_dir = active_path.parent / "quarantine"
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.utcnow().strftime("%Y%m%dT%H%M%S%fZ")
        quarantine_path = quarantine_dir / f"{active_path.name}.{state.value}.{timestamp}"
        shutil.copy2(active_path, quarantine_path)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{active_path}{suffix}")
            if sidecar.exists():
                shutil.copy2(sidecar, Path(f"{quarantine_path}{suffix}"))
        return quarantine_path

    def _index_path_has_durable_rows(self, store: SQLiteStore, expected: Dict[str, str]) -> bool:
        """Require exact active source coverage in the finished generation.

        Only rows owned solely by imported history or documents are exempt.
        Every source needs complete lexical text, even when its parser emits
        no chunks or symbols. Grammar deferrals are already absent from expected.
        """
        path = Path(store.db_path)
        if not path.exists() or ReadinessClassifier._inspect_index(path) is not None:
            return False
        remaining = set(expected)
        with store._get_connection() as connection:
            orphans: list[int] = []
            owners = store.source_inventory(connection, orphan_rowids=orphans)
            if orphans:
                raise StagedRebuildError(
                    "Staged index has orphaned lexical rows; run a full rebuild"
                )
            for owner in owners.values():
                if not owner.has_source:
                    continue
                relative = owner.relative_path
                if relative not in remaining or expected[relative] != owner.digest:
                    raise StagedRebuildError(
                        "Staged source paths or content hashes differ from the committed "
                        "snapshot; run a full rebuild"
                    )
                if owner.source_rowid is None:
                    raise StagedRebuildError(
                        "Staged index lacks complete lexical source text; run a full rebuild"
                    )
                if not owner.retained and len(owner.rowids) != 1:
                    raise StagedRebuildError(
                        "Staged source has extra lexical rows; run a full rebuild"
                    )
                remaining.remove(relative)
        if remaining:
            raise StagedRebuildError(
                f"Staged index lacks {len(remaining)} admitted source file(s); run a full rebuild"
            )
        return True

    def _resolve_ctx(self, repo_id: str) -> Optional[RepoContext]:
        """Resolve a RepoContext for the registered repository before mutation."""
        repo_info = self.registry.get_repository(repo_id)
        if not repo_info:
            return None

        repo_path = Path(repo_info.path)
        if self.repo_resolver is not None:
            ctx = self.repo_resolver.resolve(repo_path)
            if ctx is not None and ctx.repo_id == repo_id:
                return ctx
            return None

        try:
            if self.store_registry is not None:
                store = self.store_registry.get(repo_id)
            else:
                if isinstance(self.registry, RepositoryRegistry):
                    self.store_registry = StoreRegistry.for_registry(self.registry)
                    store = self.store_registry.get(repo_id)
                else:
                    if not isinstance(repo_info.index_path, (str, Path)):
                        return None
                    store = SQLiteStore(
                        str(repo_info.index_path),
                        path_resolver=PathResolver(repo_path),
                    )
        except Exception as exc:
            logger.error("Failed to resolve store for %s: %s", repo_id, exc)
            return None

        return RepoContext(
            repo_id=repo_id,
            sqlite_store=store,
            workspace_root=repo_path,
            tracked_branch=getattr(repo_info, "tracked_branch", "") or "",
            registry_entry=repo_info,
        )

    def _index_exists(self, repo_info: Any) -> bool:
        index_path = getattr(repo_info, "index_path", None)
        if index_path is not None:
            return Path(index_path).exists()
        index_location = getattr(repo_info, "index_location", None)
        if index_location is None:
            return False
        return (Path(index_location) / "current.db").exists()

    def _index_has_durable_rows(self, repo_info: Any) -> bool:
        index_path = getattr(repo_info, "index_path", None)
        if index_path is None:
            return False
        path = Path(index_path)
        if not path.exists():
            return False
        try:
            import sqlite3

            conn = sqlite3.connect(str(path))
            try:
                cursor = conn.execute(
                    "SELECT COUNT(*) FROM files WHERE is_deleted = 0 OR is_deleted IS NULL"
                )
                return int(cursor.fetchone()[0]) > 0
            finally:
                conn.close()
        except Exception:
            return False

    def _normalize_update_result(self, value: Any) -> UpdateResult:
        if isinstance(value, UpdateResult):
            return value
        if isinstance(value, int):
            return UpdateResult(indexed=value)
        return UpdateResult(failed=1, errors=[f"Unexpected update result: {value!r}"])

    def _get_changed_files(self, repo_path: Path, from_commit: str, to_commit: str) -> ChangeSet:
        """Get files changed between two commits.

        Args:
            repo_path: Repository path
            from_commit: Starting commit
            to_commit: Ending commit

        Returns:
            ChangeSet
        """
        changes = ChangeSet(added=[], modified=[], deleted=[], renamed=[])
        for change in ChangeDetector(repo_path).get_changes_since_commit(
            from_commit, to_commit, run_git=self._run_git
        ):
            path_excluded = any(part in EXCLUDED_DIR_PARTS for part in Path(change.path).parts)
            if change.change_type == "added":
                if not path_excluded:
                    changes.added.append(change.path)
            elif change.change_type == "modified":
                if not path_excluded:
                    changes.modified.append(change.path)
            elif change.change_type == "deleted":
                if not path_excluded:
                    changes.deleted.append(change.path)
            elif change.change_type == "renamed" and change.old_path:
                old_excluded = any(
                    part in EXCLUDED_DIR_PARTS for part in Path(change.old_path).parts
                )
                if old_excluded and not path_excluded:
                    changes.added.append(change.path)
                elif not old_excluded and path_excluded:
                    changes.deleted.append(change.old_path)
                elif not old_excluded and not path_excluded:
                    changes.renamed.append((change.old_path, change.path))

        return changes

    def _incremental_index_update(
        self,
        repo_id: str,
        ctx: RepoContext,
        changes: ChangeSet,
        grammar_availability: Optional[grammar_cache.GrammarAvailability] = None,
    ) -> UpdateResult:
        """Update index incrementally based on file changes.

        Args:
            repo_id: Repository ID
            changes: Set of file changes
            grammar_availability: Opts in to per-language degradation (#117):
                a file that fails with ``grammar_unavailable`` is deferred
                instead of failed; the caller drops its whole language.
                None falls back to the staged build's scoped snapshot.

        Returns:
            UpdateResult
        """
        start_time = datetime.now()
        result = UpdateResult()
        grammar_availability = self._scoped_grammar_availability(grammar_availability)

        repo_info = self.registry.get_repository(repo_id)
        if not repo_info:
            result.failed += 1
            result.errors.append(f"Repository not found: {repo_id}")
            return result

        if not self._index_exists(repo_info):
            result.failed += 1
            result.errors.append(f"Missing durable index for incremental update: {repo_id}")
            result.duration_seconds = (datetime.now() - start_time).total_seconds()
            return result

        # Use dispatcher if available, otherwise direct SQLite operations
        if self.dispatcher:
            repo_path = ctx.workspace_root

            # Handle deletions first
            for path in changes.deleted:
                try:
                    mutation = self._coerce_index_result(
                        self.dispatcher.remove_file(ctx, repo_path / path),
                        path=repo_path / path,
                    )
                    self._record_required_mutation_result(
                        result,
                        mutation,
                        success_status=IndexResultStatus.DELETED,
                        success_counter="deleted",
                        action_label=f"Failed to remove {path}",
                    )
                except Exception as e:
                    logger.error(f"Failed to remove {path}: {e}")
                    result.failed += 1
                    result.errors.append(f"Failed to remove {path}: {e}")

            # Handle renames
            for old_path, new_path in changes.renamed:
                if ctx.staging is True and not ctx.text_only and not result.text_clean:
                    # This stage will not be published. Only look for more failures.
                    ctx = replace(ctx, text_only=True)
                try:
                    old_full = repo_path / old_path
                    new_full = repo_path / new_path
                    if new_full.exists():
                        mutation = self._coerce_index_result(
                            self.dispatcher.move_file(ctx, old_full, new_full),
                            path=new_full,
                        )
                        if grammar_availability is not None and is_grammar_unavailable_result(
                            mutation
                        ):
                            # The grammar disappeared after the build started:
                            # the staged move left a chunkless row at the new
                            # path, dropped with its whole language before
                            # publish, as for an added file (#117).
                            language = mutation.language or get_language_by_extension(
                                new_full.suffix.lower()
                            )
                            result.defer(
                                language,
                                grammar_cache.unavailable_languages(
                                    [language] if language else []
                                ).get(language, ()),
                            )
                            continue
                        self._record_required_mutation_result(
                            result,
                            mutation,
                            success_status=IndexResultStatus.MOVED,
                            success_counter="moved",
                            action_label=f"Failed to move {old_path} -> {new_path}",
                        )
                    else:
                        # New path doesn't exist, just remove old
                        mutation = self._coerce_index_result(
                            self.dispatcher.remove_file(ctx, old_full),
                            path=old_full,
                        )
                        self._record_required_mutation_result(
                            result,
                            mutation,
                            success_status=IndexResultStatus.DELETED,
                            success_counter="deleted",
                            action_label=f"Failed to remove stale rename source {old_path}",
                        )
                except Exception as e:
                    logger.error(f"Failed to move {old_path} -> {new_path}: {e}")
                    result.failed += 1
                    result.errors.append(f"Failed to move {old_path} -> {new_path}: {e}")

            # Handle modifications and additions
            for path in changes.modified + changes.added:
                if ctx.staging is True and not ctx.text_only and not result.text_clean:
                    # This stage will not be published. Only look for more failures.
                    ctx = replace(ctx, text_only=True)
                try:
                    full_path = repo_path / path
                    if full_path.exists() and full_path.is_file():
                        mutation = self._coerce_index_result(
                            self.dispatcher.index_file(ctx, full_path),
                            path=full_path,
                        )
                        if grammar_availability is not None and is_grammar_unavailable_result(
                            mutation
                        ):
                            # The grammar disappeared after the build started.
                            language = mutation.language or get_language_by_extension(
                                full_path.suffix.lower()
                            )
                            result.defer(
                                language,
                                grammar_cache.unavailable_languages(
                                    [language] if language else []
                                ).get(language, ()),
                            )
                            continue
                        if is_unsupported_file_result(mutation):
                            # No plugin stores this file; the full walk ignores
                            # it, so incremental sync must too (#111).
                            self._merge_semantic_result(result, mutation.semantic)
                            result.ignored += 1
                            if path in changes.modified:
                                # A full rebuild would drop the stale row.
                                self._record_required_mutation_result(
                                    result,
                                    self._coerce_index_result(
                                        self.dispatcher.remove_file(ctx, full_path),
                                        path=full_path,
                                    ),
                                    success_status=IndexResultStatus.DELETED,
                                    success_counter="deleted",
                                    action_label=f"Failed to remove unindexable {path}",
                                )
                            continue
                        self._record_required_mutation_result(
                            result,
                            mutation,
                            success_status=IndexResultStatus.INDEXED,
                            success_counter="indexed",
                            action_label=f"Failed to index {path}",
                        )
                    else:
                        result.skipped += 1
                        result.errors.append(f"Failed to index {path}: file missing at dispatch")
                except Exception as e:
                    logger.error(f"Failed to index {path}: {e}")
                    result.failed += 1
                    result.errors.append(f"Failed to index {path}: {e}")
        else:
            result.failed += 1
            result.errors.append("No dispatcher available for incremental update")

        result.duration_seconds = (datetime.now() - start_time).total_seconds()
        return result

    def _coerce_index_result(self, value: object, *, path: Path) -> IndexResult:
        if isinstance(value, IndexResult):
            return value
        return IndexResult(
            status=IndexResultStatus.ERROR,
            path=path,
            observed_hash=None,
            actual_hash=None,
            error=f"Unexpected mutation result: {value!r}",
        )

    def _record_required_mutation_result(
        self,
        result: UpdateResult,
        mutation: IndexResult,
        *,
        success_status: IndexResultStatus,
        success_counter: str,
        action_label: str,
    ) -> None:
        self._merge_semantic_result(result, mutation.semantic)
        if mutation.semantic and (
            mutation.semantic.get("semantic_failed") or mutation.semantic.get("semantic_blocked")
        ):
            result.failed += 1
            result.errors.append("Required semantic mutation did not complete")
            if not self._semantic_storage_closeout(mutation.semantic):
                result.semantic_only_failures += 1
                result.semantic_only_errors += 1
            return
        if mutation.status == success_status:
            setattr(result, success_counter, getattr(result, success_counter) + 1)
            return

        detail = mutation.error or mutation.status.value
        if mutation.status in {
            IndexResultStatus.SKIPPED_UNCHANGED,
            IndexResultStatus.SKIPPED_TOCTOU,
        }:
            result.skipped += 1
            result.errors.append(f"{action_label}: skipped required mutation ({detail})")
            return

        result.failed += 1
        result.errors.append(f"{action_label}: {detail}")

    def _merge_semantic_result(
        self, result: UpdateResult, semantic: Optional[Dict[str, Any]]
    ) -> None:
        if not semantic:
            return
        if result.semantic is None:
            result.semantic = {
                "summaries_written": 0,
                "summary_chunks_attempted": 0,
                "summary_missing_chunks": 0,
                "semantic_indexed": 0,
                "semantic_failed": 0,
                "semantic_skipped": 0,
                "semantic_blocked": 0,
                "vectors_deleted": 0,
                "mappings_deleted": 0,
                "summaries_deleted": 0,
                "summaries_preserved": 0,
                "semantic_stage": "not_run",
                "semantic_error": None,
            }
        for key in [
            "summaries_written",
            "summary_chunks_attempted",
            "summary_missing_chunks",
            "semantic_indexed",
            "semantic_failed",
            "semantic_skipped",
            "semantic_blocked",
            "vectors_deleted",
            "mappings_deleted",
            "summaries_deleted",
            "summaries_preserved",
        ]:
            result.semantic[key] = result.semantic.get(key, 0) + int(semantic.get(key, 0) or 0)

        stage = semantic.get("semantic_stage")
        if stage:
            result.semantic["semantic_stage"] = stage
        if semantic.get("semantic_error"):
            result.semantic["semantic_error"] = semantic.get("semantic_error")
        for key in [
            "summary_call_timed_out",
            "summary_call_file_path",
            "summary_call_chunk_ids",
            "summary_call_timeout_seconds",
            "storage_failure_family",
            "storage_failure_reason",
            "storage_failure_message",
            "storage_diagnostics",
            "runtime_restore_declined_reason",
        ]:
            if key in semantic:
                result.semantic[key] = semantic.get(key)

    def _should_full_reindex(self, repo_path: Path, changes: ChangeSet) -> bool:
        """Decide whether change volume warrants a full reindex."""
        listing = read_git_inventory(["ls-files", "-z"], repo_path, self._run_git)
        total = sum(1 for _ in nul_fields(listing))
        return total > 0 and changes.total_changes() / total >= 0.5

    def _semantic_stage_error(self, semantic: Optional[Dict[str, Any]]) -> Optional[str]:
        """Return an exact force-full blocker when the semantic stage did not finish cleanly."""
        if not semantic:
            return None

        stage = semantic.get("semantic_stage")
        if stage in {None, "not_run", "skipped", "indexed"}:
            if semantic.get("semantic_failed", 0) or semantic.get("semantic_blocked", 0):
                return "Semantic stage has failed or blocked files"
            return None

        error = semantic.get("semantic_error")
        if isinstance(error, str) and error.strip():
            return error.strip()

        blocker = semantic.get("semantic_blocker")
        if isinstance(blocker, dict):
            message = blocker.get("message")
            if isinstance(message, str) and message.strip():
                return message.strip()

        return f"Semantic stage ended with {stage}"

    @staticmethod
    def _accepts_keyword(func: Any, name: str) -> bool:
        try:
            parameters = inspect.signature(func).parameters.values()
        except TypeError, ValueError:
            return False
        return any(
            parameter.name == name or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )

    def _low_level_stage_error(self, low_level: Optional[Dict[str, Any]]) -> Optional[str]:
        """Return an exact lexical/storage blocker before semantic-stage accounting starts."""
        if not low_level:
            return None

        blocker = low_level.get("low_level_blocker")
        if isinstance(blocker, dict):
            message = blocker.get("message")
            if isinstance(message, str) and message.strip():
                return message.strip()

        stage = low_level.get("lexical_stage")
        if stage in {None, "not_run", "completed"}:
            return None
        return f"Lexical stage ended with {stage}"

    def _full_index(
        self,
        repo_id: str,
        ctx: RepoContext,
        progress_callback: Optional[Any] = None,
        grammar_availability: Optional[grammar_cache.GrammarAvailability] = None,
    ) -> UpdateResult:
        """Perform full repository indexing.

        ``grammar_availability`` (or, when None, the staged build's scoped
        snapshot) opts the walk in to per-language degradation (#117) when the
        dispatcher supports it.

        Args:
            repo_id: Repository ID

        Returns:
            UpdateResult with durability/failure details
        """
        start_time = datetime.now()
        result = UpdateResult()
        grammar_availability = self._scoped_grammar_availability(grammar_availability)
        repo_info = self.registry.get_repository(repo_id)
        if not repo_info:
            result.failed += 1
            result.errors.append(f"Repository not found: {repo_id}")
            return result

        if not self.dispatcher:
            logger.error("No dispatcher available for indexing")
            result.failed += 1
            result.errors.append("No dispatcher available for indexing")
            return result

        repo_path = ctx.workspace_root

        # Ensure index directory exists
        index_dir = Path(repo_info.index_location)
        index_dir.mkdir(parents=True, exist_ok=True)

        # Index the directory. A shutdown request stops the walk between files.
        logger.info(f"Starting full index of {repo_info.name}")
        cancel_kwargs: Dict[str, Any] = {}
        if self._accepts_keyword(self.dispatcher.index_directory, "cancel_check"):
            cancel_kwargs["cancel_check"] = self._shutdown.is_set
        if grammar_availability is not None and self._accepts_keyword(
            self.dispatcher.index_directory, "grammar_availability"
        ):
            cancel_kwargs["grammar_availability"] = grammar_availability
        try:
            if progress_callback is None:
                stats = self.dispatcher.index_directory(
                    ctx, repo_path, recursive=True, **cancel_kwargs
                )
            else:
                try:
                    stats = self.dispatcher.index_directory(
                        ctx,
                        repo_path,
                        recursive=True,
                        progress_callback=progress_callback,
                        **cancel_kwargs,
                    )
                except TypeError as exc:
                    if "progress_callback" not in str(exc):
                        raise
                    stats = self.dispatcher.index_directory(
                        ctx, repo_path, recursive=True, **cancel_kwargs
                    )
        except Exception as exc:
            result.failed += 1
            result.errors.append(f"Full index failed: {exc}")
            result.duration_seconds = (datetime.now() - start_time).total_seconds()
            return result

        total_indexed = stats.get("indexed_files", 0) if isinstance(stats, dict) else 0
        failed_files = stats.get("failed_files", 0) if isinstance(stats, dict) else 0
        errors = stats.get("errors", []) if isinstance(stats, dict) else []
        result.indexed = total_indexed
        result.failed = failed_files
        if isinstance(stats, dict) and isinstance(stats.get("degraded_languages"), dict):
            for language, entry in stats["degraded_languages"].items():
                if isinstance(entry, dict):
                    result.defer(
                        language, entry.get("grammars") or (), int(entry.get("files") or 0)
                    )
        if isinstance(stats, dict):
            result.semantic = {
                "summaries_written": stats.get("summaries_written", 0),
                "summary_chunks_attempted": stats.get("summary_chunks_attempted", 0),
                "summary_missing_chunks": stats.get("summary_missing_chunks", 0),
                "summary_passes": stats.get("summary_passes", 0),
                "summary_remaining_chunks": stats.get("summary_remaining_chunks", 0),
                "summary_scope_drained": stats.get("summary_scope_drained", True),
                "summary_continuation_required": stats.get("summary_continuation_required", False),
                "summary_call_timed_out": stats.get("summary_call_timed_out", False),
                "summary_call_file_path": stats.get("summary_call_file_path"),
                "summary_call_chunk_ids": stats.get("summary_call_chunk_ids", []),
                "summary_call_timeout_seconds": stats.get("summary_call_timeout_seconds"),
                "semantic_indexed": stats.get("semantic_indexed", 0),
                "semantic_failed": stats.get("semantic_failed", 0),
                "semantic_skipped": stats.get("semantic_skipped", 0),
                "semantic_blocked": stats.get("semantic_blocked", 0),
                "semantic_stage": stats.get("semantic_stage"),
                "semantic_error": stats.get("semantic_error"),
                "storage_failure_family": stats.get("storage_failure_family"),
                "storage_failure_reason": stats.get("storage_failure_reason"),
                "storage_failure_message": stats.get("storage_failure_message"),
                "storage_diagnostics": stats.get("storage_diagnostics"),
                "runtime_restore_declined_reason": stats.get("runtime_restore_declined_reason"),
            }
            if stats.get("low_level_blocker") is not None or stats.get("lexical_stage") not in {
                None,
                "not_run",
                "completed",
            }:
                result.low_level = {
                    "lexical_stage": stats.get("lexical_stage"),
                    "lexical_files_attempted": stats.get("lexical_files_attempted", 0),
                    "lexical_files_completed": stats.get("lexical_files_completed", 0),
                    "last_progress_path": stats.get("last_progress_path"),
                    "in_flight_path": stats.get("in_flight_path"),
                    "low_level_blocker": stats.get("low_level_blocker"),
                    "storage_diagnostics": stats.get("storage_diagnostics"),
                }
        result.errors.extend(str(error) for error in errors)
        low_level_error = self._low_level_stage_error(result.low_level)
        if low_level_error:
            result.errors.append(low_level_error)
        semantic_error = self._semantic_stage_error(result.semantic)
        if semantic_error:
            result.errors.append(semantic_error)
            if not self._semantic_storage_closeout(result.semantic or {}):
                result.semantic_only_errors += 1
        result.duration_seconds = (datetime.now() - start_time).total_seconds()
        logger.info(f"Indexed {total_indexed} files in {repo_info.name}")

        return result

    def _has_remote_artifact(self, repo_id: str, commit: str) -> bool:
        """Check if remote artifact exists for commit.

        Args:
            repo_id: Repository ID
            commit: Git commit SHA

        Returns:
            True if artifact exists
        """
        # Local artifact store fallback (can be extended to GitHub/cloud providers).
        return self.artifact_manager.has_artifact(repo_id, commit)

    def _download_commit_index(self, repo_id: str, commit: str) -> bool:
        """Download index artifact for specific commit.

        Args:
            repo_id: Repository ID
            commit: Git commit SHA

        Returns:
            True if successful
        """
        # Legacy extraction replaces live SQLite/Qdrant files. Until artifacts use
        # staged generation publication, build locally instead of admitting it.
        logger.info("Artifact restore requires staged generation publication for %s", repo_id)
        return False

    def create_commit_artifact(self, repo_id: str) -> Optional[Path]:
        """Create index artifact for current commit.

        Args:
            repo_id: Repository ID

        Returns:
            Path to created artifact or None
        """
        repo_info = self.registry.get_repository(repo_id)
        if not repo_info:
            return None

        commit = repo_info.current_commit
        if not commit:
            return None

        if repo_info.index_path and self._read_generation_degradation(Path(repo_info.index_path)):
            # A generation that left languages out is never shared (#117).
            logger.warning("Not creating a commit artifact: index coverage is degraded")
            return None
        index_path = Path(repo_info.index_location)
        return self.artifact_manager.create_commit_artifact(repo_id, commit, index_path)

    def enqueue_full_rescan(
        self,
        repo_id: str,
        *,
        expected_registration_id: Optional[str] = None,
        require_auto_sync: bool = False,
    ) -> IndexSyncResult:
        """Trigger a guarded full rescan without bypassing the tracked-branch check."""
        return self.sync_repository_index(
            repo_id,
            force_full=True,
            expected_registration_id=expected_registration_id,
            require_auto_sync=require_auto_sync,
            reason="full rescan enqueued (force-push detected)",
        )

    def _runtime_paths(self, repo_info: Any) -> Tuple[Path, Path]:
        index_location = Path(repo_info.index_location)
        return Path(repo_info.index_path), index_location / "semantic_qdrant"

    def _snapshot_active_runtime(self, repo_info: Any) -> RuntimeSnapshot:
        db_path, qdrant_path = self._runtime_paths(repo_info)
        backup_dir = Path(tempfile.mkdtemp(prefix="mcp-index-runtime-"))
        backup_db = backup_dir / "current.db"
        backup_qdrant = backup_dir / "semantic_qdrant"
        counts_before = self._read_runtime_counts(db_path)
        if db_path.exists():
            shutil.copy2(db_path, backup_db)
        sqlite_sidecars: List[str] = []
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                try:
                    shutil.copy2(sidecar, backup_dir / sidecar.name)
                except FileNotFoundError:
                    continue
                sqlite_sidecars.append(suffix)
        if qdrant_path.exists():
            shutil.copytree(qdrant_path, backup_qdrant)
        return RuntimeSnapshot(
            backup_dir=backup_dir,
            db_path=db_path,
            qdrant_path=qdrant_path,
            db_existed=db_path.exists(),
            qdrant_existed=qdrant_path.exists(),
            counts_before=counts_before,
            sqlite_sidecars=sqlite_sidecars,
        )

    def _restore_zero_summary_runtime_if_needed(
        self,
        repo_id: str,
        repo_info: Any,
        ctx: RepoContext,
        result: UpdateResult,
        snapshot: RuntimeSnapshot,
    ) -> Optional[RuntimeRestoreResult]:
        semantic = result.semantic or {}
        timed_out = semantic.get("semantic_stage") == "blocked_summary_call_timeout"
        storage_closeout = self._semantic_storage_closeout(semantic)
        zero_summary = int(semantic.get("summaries_written", 0) or 0) == 0
        zero_vectors = self._read_runtime_counts(snapshot.db_path).get("semantic_points", 0) == 0
        if (timed_out or storage_closeout) and (not zero_summary or not zero_vectors):
            semantic["runtime_restore_declined_reason"] = (
                "authoritative summaries or semantic vectors were already written"
            )
            result.semantic = semantic
        if not (timed_out or storage_closeout) or not zero_summary or not zero_vectors:
            self._cleanup_runtime_snapshot(snapshot)
            return None

        # Other processes can still hold this database or vector store. Copying
        # over their files cannot provide a coherent rollback; retain the fence.
        semantic["runtime_restore_performed"] = False
        semantic["runtime_restore_mode"] = None
        semantic["runtime_restore_declined_reason"] = (
            "Live runtime handles may exist; staged generation rebuild required"
        )
        semantic["runtime_counts_before"] = dict(snapshot.counts_before)
        semantic["runtime_counts_after"] = self._read_runtime_counts(snapshot.db_path)
        result.semantic = semantic
        self.registry.update_staleness_reason(repo_id, "partial_index_failure")
        self._cleanup_runtime_snapshot(snapshot)
        return None

    def _release_superseded_live_handles(self, repo_id: str, previous_owner: Any) -> None:
        """Release the handles of the generation a publish just superseded.

        Runs after ``publish_generation``: a query still holding the old store
        finishes on its open connection and is then refused by its generation
        recheck. Never raises, because the publication already happened (#145).
        """
        try:
            if self.store_registry is not None:
                self.store_registry.close(repo_id, expected_owner=previous_owner)
            if self.dispatcher is not None and hasattr(self.dispatcher, "evict_repository_state"):
                self.dispatcher.evict_repository_state(
                    repo_id, previous_owner.path, expected_owner=previous_owner
                )
        except Exception as exc:
            logger.warning("Superseded generation handles remain open: %s", type(exc).__name__)

    def _release_runtime_handles(
        self,
        repo_id: str,
        repo_info: Any,
        ctx: Optional[RepoContext],
        *,
        live: bool = True,
    ) -> None:
        if live and self.store_registry is not None:
            self.store_registry.close(repo_id, expected_owner=repo_info)
        sqlite_store = getattr(ctx, "sqlite_store", None) if ctx is not None else None
        if sqlite_store is not None:
            sqlite_store.close()
        if self.dispatcher is not None and hasattr(self.dispatcher, "evict_repository_state"):
            if live:
                self.dispatcher.evict_repository_state(
                    repo_id, repo_info.path, expected_owner=repo_info
                )
            if ctx is not None and ctx.staging:
                self.dispatcher.evict_repository_state(
                    repo_id, repo_info.path, expected_owner=ctx.registry_entry
                )
                # Plugin workers built per-file state against the disposable
                # staging copy; drop them while queries are still fenced so that
                # state cannot accumulate across rebuilds (#114). Worker eviction
                # is repository-wide, so a stale stage whose registration or
                # generation was replaced must leave the replacement's workers.
                release_workers = getattr(self.dispatcher, "release_staged_plugin_workers", None)
                if callable(release_workers) and self._stage_owns_workers(repo_id, repo_info):
                    release_workers(repo_id)

    def _deletions_present_in_tree(
        self, repo_id: str, repo_path: Path, commit: str, deleted: List[str]
    ) -> List[str]:
        """Deleted drift paths that ``commit`` still holds and the indexer stores.

        The tree is clean at ``commit`` (checked by the caller), so admission
        is judged on the checkout. A git failure treats every deletion as a
        conflict, which makes the caller rebuild instead of deleting.
        """
        if not deleted:
            return []
        try:
            listing = self._run_git(["ls-tree", "-r", "-z", "--name-only", commit], repo_path)
        except OSError, subprocess.SubprocessError, RebuildShutdownRequested:
            return list(deleted)
        committed = {os.fsdecode(entry) for entry in listing.stdout.split(b"\0") if entry}
        is_excluded = build_walker_filter(repo_path)
        return [
            path
            for path in deleted
            if path in committed
            and self._stage_admission_reason(repo_id, repo_path, path, is_excluded) is None
        ]

    def _stage_admission_reason(
        self, repo_id: str, root: Path, relative: str, is_excluded
    ) -> Optional[str]:
        """Ask the dispatcher's shared admission predicate about a staged path."""
        admission = getattr(self.dispatcher, "index_admission_reason", None)
        if not callable(admission):
            return None
        reason = admission(repo_id, root / relative, root, is_excluded)
        return reason if isinstance(reason, str) else None

    def _stage_owns_workers(self, repo_id: str, owner: Any) -> bool:
        """Return True unless the repository's workers may belong to a newer owner.

        They are the stage's own while the registry names its admitted owner,
        and also once the repository is unregistered: nobody else is left to
        release them then.
        """
        try:
            current = self.registry.get_repository(repo_id)
        except Exception as exc:
            logger.debug("Stage owner lookup failed: %s", type(exc).__name__)
            return False
        return current is None or (
            getattr(current, "registration_id", None) == getattr(owner, "registration_id", None)
            and getattr(current, "index_generation", None)
            == getattr(owner, "index_generation", None)
        )

    def _cleanup_runtime_snapshot(self, snapshot: RuntimeSnapshot) -> None:
        shutil.rmtree(snapshot.backup_dir, ignore_errors=True)

    def _read_runtime_counts(self, db_path: Path) -> Dict[str, int]:
        counts = {
            "files": 0,
            "code_chunks": 0,
            "chunk_summaries": 0,
            "semantic_points": 0,
        }
        if not db_path.exists():
            return counts
        try:
            with sqlite3.connect(db_path) as conn:
                for table in counts:
                    row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                    counts[table] = int(row[0]) if row else 0
        except sqlite3.Error:
            return counts
        return counts

    def _format_sync_error_with_restore_context(
        self,
        error: str,
        restore_result: Optional[RuntimeRestoreResult],
    ) -> str:
        if restore_result is None or not restore_result.restored:
            return error
        return (
            f"{error} [runtime restored via {restore_result.mode}; "
            f"counts {restore_result.counts_before} -> {restore_result.counts_after}]"
        )

    def _force_full_exit_trace_path(self, repo_info: Any) -> Path:
        return Path(repo_info.index_location) / _FORCE_FULL_EXIT_TRACE

    def _trace_timestamp(self) -> str:
        return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

    def _read_force_full_exit_trace(self, repo_info: Any) -> Optional[Dict[str, Any]]:
        path = self._force_full_exit_trace_path(repo_info)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return None

    def _start_force_full_exit_trace(self, repo_info: Any, update: Dict[str, Any]) -> None:
        """Replace the trace with a fresh one for a new force-full run.

        Fields an earlier run left (``lexical_*``, ``semantic_*``,
        ``summary_*``) must not describe this run (#112).
        """
        self._store_force_full_exit_trace(repo_info, dict(update))

    def _write_force_full_exit_trace(self, repo_info: Any, update: Dict[str, Any]) -> None:
        """Merge ``update`` into the current run's trace."""
        payload = self._read_force_full_exit_trace(repo_info) or {}
        payload.update(update)
        self._store_force_full_exit_trace(repo_info, payload)

    def _store_force_full_exit_trace(self, repo_info: Any, payload: Dict[str, Any]) -> None:
        path = self._force_full_exit_trace_path(repo_info)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload["trace_timestamp"] = self._trace_timestamp()
        temp_path = path.with_suffix(".json.tmp")
        temp_path.write_text(json.dumps(payload, sort_keys=True, indent=2), encoding="utf-8")
        temp_path.replace(path)

    def _force_full_trace_process_alive(self, trace: Dict[str, Any]) -> Optional[bool]:
        process_id = trace.get("process_id")
        if not isinstance(process_id, int) or process_id <= 0:
            return None
        try:
            os.kill(process_id, 0)
        except OSError:
            return False
        return True

    def _make_force_full_progress_callback(
        self,
        *,
        repo_info: Any,
        current_commit: Optional[str],
        indexed_commit_before: Optional[str],
    ) -> Any:
        def callback(snapshot: Dict[str, Any]) -> None:
            previous_trace = self._read_force_full_exit_trace(repo_info) or {}
            last_progress_path = snapshot.get("last_progress_path")
            if last_progress_path is None:
                last_progress_path = previous_trace.get("last_progress_path")
            self._write_force_full_exit_trace(
                repo_info,
                {
                    "status": "running",
                    "stage": snapshot.get("stage"),
                    "stage_family": snapshot.get("stage_family"),
                    "current_commit": current_commit,
                    "indexed_commit_before": indexed_commit_before,
                    "last_progress_path": last_progress_path,
                    "in_flight_path": snapshot.get("in_flight_path"),
                    "summary_call_timed_out": snapshot.get("summary_call_timed_out", False),
                    "summary_call_file_path": snapshot.get("summary_call_file_path"),
                    "summary_call_chunk_ids": snapshot.get("summary_call_chunk_ids", []),
                    "summary_call_timeout_seconds": snapshot.get("summary_call_timeout_seconds"),
                    "process_id": os.getpid(),
                    "blocker_source": snapshot.get("blocker_source"),
                    "semantic_stage": snapshot.get("semantic_stage"),
                    "lexical_stage": snapshot.get("lexical_stage"),
                    "storage_failure_family": snapshot.get("storage_failure_family"),
                    "storage_failure_reason": snapshot.get("storage_failure_reason"),
                    "storage_failure_message": snapshot.get("storage_failure_message"),
                    "storage_diagnostics": snapshot.get("storage_diagnostics"),
                    "runtime_restore_performed": snapshot.get("runtime_restore_performed"),
                    "runtime_restore_mode": snapshot.get("runtime_restore_mode"),
                    "runtime_restore_declined_reason": snapshot.get(
                        "runtime_restore_declined_reason"
                    ),
                },
            )

        return callback

    def _trace_blocker_source(self, result: UpdateResult) -> str:
        if result.low_level is not None:
            return "lexical_mutation"
        semantic = result.semantic or {}
        blocker = semantic.get("semantic_blocker")
        if isinstance(blocker, dict) and blocker.get("code") == "storage_closeout":
            return "storage_closeout"
        if semantic.get("storage_failure_family"):
            return "storage_closeout"
        if semantic.get("summary_call_timed_out"):
            return "summary_call_shutdown"
        return "final_closeout"

    def _finalize_running_force_full_trace_as_interrupted(
        self,
        *,
        repo_info: Any,
        current_commit: Optional[str],
        indexed_commit_before: Optional[str],
    ) -> None:
        previous_trace = self._read_force_full_exit_trace(repo_info) or {}
        if previous_trace.get("status") != "running":
            return
        self._write_force_full_exit_trace(
            repo_info,
            {
                "status": "interrupted",
                "stage": previous_trace.get("stage") or "force_full_interrupted",
                "stage_family": previous_trace.get("stage_family") or "final_closeout",
                "current_commit": current_commit,
                "indexed_commit_before": indexed_commit_before,
                "last_progress_path": previous_trace.get("last_progress_path"),
                "in_flight_path": previous_trace.get("in_flight_path"),
                "summary_call_timed_out": previous_trace.get("summary_call_timed_out", False),
                "summary_call_file_path": previous_trace.get("summary_call_file_path"),
                "summary_call_chunk_ids": previous_trace.get("summary_call_chunk_ids", []),
                "summary_call_timeout_seconds": previous_trace.get("summary_call_timeout_seconds"),
                "process_id": previous_trace.get("process_id"),
                "blocker_source": previous_trace.get("blocker_source") or "process_interrupt",
                "semantic_stage": previous_trace.get("semantic_stage"),
                "lexical_stage": previous_trace.get("lexical_stage"),
                "storage_failure_family": previous_trace.get("storage_failure_family"),
                "storage_failure_reason": previous_trace.get("storage_failure_reason"),
                "storage_failure_message": previous_trace.get("storage_failure_message"),
                "storage_diagnostics": previous_trace.get("storage_diagnostics"),
                "runtime_restore_performed": previous_trace.get("runtime_restore_performed"),
                "runtime_restore_mode": previous_trace.get("runtime_restore_mode"),
                "runtime_restore_declined_reason": previous_trace.get(
                    "runtime_restore_declined_reason"
                ),
            },
        )

    def _semantic_storage_closeout(self, semantic: Dict[str, Any]) -> bool:
        blocker = semantic.get("semantic_blocker")
        if isinstance(blocker, dict) and blocker.get("code") == "storage_closeout":
            return True
        return bool(semantic.get("storage_failure_family"))

    def iter_repository_sync(
        self, *, force_full: bool = False
    ) -> Iterator[Tuple[str, str, Optional[IndexSyncResult]]]:
        """Yield snapshot ID, name and outcome. Inactive or manual entries yield None."""
        # Cached commits can agree even though HEAD advanced while the watcher
        # was stopped. The locked sync observes Git and rechecks the owner.
        for repo_id, info in self.registry.get_all_repositories().items():
            if not info.auto_sync or not info.active:
                yield repo_id, info.name, None
                continue
            result = self.sync_repository_index(
                repo_id,
                expected_registration_id=info.registration_id,
                require_auto_sync=True,
                force_full=force_full,
                reason="operator requested --force-full" if force_full else None,
                **({"operator_request": True} if force_full else {}),
            )
            yield repo_id, info.name, result

    def sync_all_repositories(self, *, force_full: bool = False) -> Dict[str, IndexSyncResult]:
        """Check each active auto-sync registration against live Git, serially."""
        return {
            repo_id: result
            for repo_id, _, result in self.iter_repository_sync(force_full=force_full)
            if result is not None
        }

    def get_repository_status(self, repo_id: str) -> Dict[str, Any]:
        """Get detailed status of a repository's index.

        Args:
            repo_id: Repository ID

        Returns:
            Status dictionary
        """
        repo_info = self.registry.get_repository(repo_id)
        if not repo_info:
            return {"error": "Repository not found"}

        status = {
            "repo_id": repo_id,
            "name": repo_info.name,
            "path": repo_info.path,
            "current_commit": repo_info.current_commit,
            "last_indexed_commit": repo_info.last_indexed_commit,
            "last_indexed": repo_info.last_indexed,
            "needs_update": repo_info.needs_update(),
            "auto_sync": repo_info.auto_sync,
            "artifact_enabled": repo_info.artifact_enabled,
            "artifact_backend": repo_info.artifact_backend,
            "artifact_health": repo_info.artifact_health,
            "last_sync_error": getattr(repo_info, "last_sync_error", None),
        }

        # Check index file
        index_path = Path(repo_info.index_path or Path(repo_info.index_location) / "current.db")
        if index_path.exists():
            status["index_exists"] = True
            status["index_size_mb"] = index_path.stat().st_size / (1024 * 1024)
        else:
            status["index_exists"] = False
            status["index_size_mb"] = 0
        trace = self._read_force_full_exit_trace(repo_info)
        if trace is not None and trace.get("status") == "running":
            is_alive = self._force_full_trace_process_alive(trace)
            if is_alive is False:
                self._write_force_full_exit_trace(
                    repo_info,
                    {
                        "status": "interrupted",
                        "stage": trace.get("stage") or "force_full_interrupted",
                        "stage_family": trace.get("stage_family") or "final_closeout",
                        "current_commit": trace.get("current_commit") or repo_info.current_commit,
                        "indexed_commit_before": trace.get("indexed_commit_before")
                        or repo_info.last_indexed_commit,
                        "last_progress_path": trace.get("last_progress_path"),
                        "in_flight_path": trace.get("in_flight_path"),
                        "summary_call_timed_out": trace.get("summary_call_timed_out", False),
                        "summary_call_file_path": trace.get("summary_call_file_path"),
                        "summary_call_chunk_ids": trace.get("summary_call_chunk_ids", []),
                        "summary_call_timeout_seconds": trace.get("summary_call_timeout_seconds"),
                        "process_id": trace.get("process_id"),
                        "blocker_source": trace.get("blocker_source") or "process_interrupt",
                        "semantic_stage": trace.get("semantic_stage"),
                        "lexical_stage": trace.get("lexical_stage"),
                        "storage_failure_family": trace.get("storage_failure_family"),
                        "storage_failure_reason": trace.get("storage_failure_reason"),
                        "storage_failure_message": trace.get("storage_failure_message"),
                        "storage_diagnostics": trace.get("storage_diagnostics"),
                        "runtime_restore_performed": trace.get("runtime_restore_performed"),
                        "runtime_restore_mode": trace.get("runtime_restore_mode"),
                        "runtime_restore_declined_reason": trace.get(
                            "runtime_restore_declined_reason"
                        ),
                    },
                )
                trace = self._read_force_full_exit_trace(repo_info)
        if trace is not None:
            status["force_full_exit_trace"] = trace

        status.update(build_health_row(repo_info, registry=self.registry))

        return status
