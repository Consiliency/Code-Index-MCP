"""Shared repository readiness contracts for query and status surfaces."""

from __future__ import annotations

import contextvars
import json
import os
import sqlite3
import subprocess
import threading
from collections import OrderedDict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Sequence

from mcp_server.config.index_config import indexing_disabled, indexing_disabled_message
from mcp_server.core.parse_failures import files_to_retry, refusal_advice, shown_names
from mcp_server.indexing.lock_registry import (
    failed_build_kept_index,
    kept_index,
    live_rebuild_owner,
    names_index_file,
)
from mcp_server.security.path_allowlist import may_show
from mcp_server.storage.repo_identity import compute_repo_id
from mcp_server.storage.sqlite_store import (
    evaluate_chunk_scheme,
    read_coverage_marker,
    read_semantic_incomplete,
)
from mcp_server.utils.subprocess_env import get_full_env

#: ``coverage.state`` values (Consiliency/Code-Index-MCP#117).
COVERAGE_COMPLETE = "complete"
COVERAGE_DEGRADED = "degraded"

#: How many incomplete files one ``coverage`` lists; their number is always exact (#208).
_LISTED_FILES = 100

#: The MCP tool, and what does the same on the command line, which has no ``reindex``.
REINDEX = "reindex (`mcp-index repository sync`)"
# Builds are refused while tracked files are edited, so this comes before any other step.
SETTLE_EDITS = "Commit or discard tracked edits"


class RepositoryReadinessState(str, Enum):
    READY = "ready"
    UNREGISTERED_REPOSITORY = "unregistered_repository"
    MISSING_INDEX = "missing_index"
    INDEX_EMPTY = "index_empty"
    STALE_COMMIT = "stale_commit"
    WRONG_BRANCH = "wrong_branch"
    INDEX_BUILDING = "index_building"
    UNSUPPORTED_WORKTREE = "unsupported_worktree"
    AMBIGUOUS_SELECTOR = "ambiguous_selector"
    CORRUPT_SQLITE = "corrupt_sqlite"
    INDEX_LOCKED = "index_locked"
    MISSING_SCHEMA = "missing_schema"
    MISSING_PROVENANCE = "missing_provenance"
    SCHEME_MISMATCH = "scheme_mismatch"
    INDEX_REBUILDING = "index_rebuilding"


#: States that a successful build of the current commit ends.
SETTLED_BY_A_BUILD = {
    RepositoryReadinessState.MISSING_INDEX,
    RepositoryReadinessState.INDEX_EMPTY,
    RepositoryReadinessState.STALE_COMMIT,
    RepositoryReadinessState.CORRUPT_SQLITE,
    RepositoryReadinessState.MISSING_SCHEMA,
    RepositoryReadinessState.MISSING_PROVENANCE,
    RepositoryReadinessState.SCHEME_MISMATCH,
    RepositoryReadinessState.INDEX_REBUILDING,
}


class SemanticReadinessState(str, Enum):
    READY = "ready"
    ENRICHMENT_UNAVAILABLE = "enrichment_unavailable"
    SUMMARIES_MISSING = "summaries_missing"
    VECTORS_MISSING = "vectors_missing"
    VECTOR_DIMENSION_MISMATCH = "vector_dimension_mismatch"
    PROFILE_MISMATCH = "profile_mismatch"
    SEMANTIC_STALE = "semantic_stale"


@dataclass(frozen=True)
class RepositoryReadiness:
    state: RepositoryReadinessState
    repository_id: Optional[str] = None
    repository_name: Optional[str] = None
    registered_path: Optional[str] = None
    requested_path: Optional[str] = None
    tracked_branch: Optional[str] = None
    current_branch: Optional[str] = None
    current_commit: Optional[str] = None
    last_indexed_commit: Optional[str] = None
    index_path: Optional[str] = None
    remediation: Optional[str] = None
    #: Language coverage of the published generation
    #: (Consiliency/Code-Index-MCP#117): ``{"state": "complete"}``, or
    #: ``{"state": "degraded", ...}`` when languages were left out because
    #: their grammars were unavailable, or files are incomplete because their
    #: plugin could not parse them (#208). Additive: ``state`` stays ``ready``.
    #: None when no index could be inspected.
    coverage: Optional[dict[str, Any]] = None
    #: A staged rebuild whose owner is alive (Consiliency/Code-Index-MCP#145):
    #: ``{"in_progress": True, "target_commit": ..., "started_at": ...}``. The
    #: state above then describes the published generation, which keeps
    #: serving queries until the build publishes, unless it was already refused
    #: when the build began. None when no live build runs.
    rebuild: Optional[dict[str, Any]] = None
    #: A build would be refused, or fail again over the same files, until the user
    #: changes something. ``remediation`` then says what, and no text may name only
    #: the command that builds.
    build_refused: bool = False

    @property
    def ready(self) -> bool:
        return self.state == RepositoryReadinessState.READY

    @property
    def serving_stale(self) -> bool:
        """True while a live rebuild indexes a newer commit than the published one.

        Query tools then serve the published generation and label the results
        ``stale_commit``; every other non-ready state stays fail-closed (#145).
        """
        return bool(
            self.state == RepositoryReadinessState.STALE_COMMIT
            and self.rebuild
            and self.current_commit
            and self.last_indexed_commit
            and self.current_commit != self.last_indexed_commit
            and self.rebuild.get("target_commit") == self.current_commit
        )

    @property
    def queryable(self) -> bool:
        """True when indexed query tools may serve the published generation."""
        return self.ready or self.serving_stale

    @property
    def code(self) -> Optional[str]:
        return None if self.ready else self.state.value

    @property
    def coverage_degraded(self) -> bool:
        return bool(self.coverage) and self.coverage.get("state") == COVERAGE_DEGRADED

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "ready": self.ready,
            "code": self.code,
            "repository_id": self.repository_id,
            "repository_name": self.repository_name,
            "registered_path": self.registered_path,
            "requested_path": self.requested_path,
            "tracked_branch": self.tracked_branch,
            "current_branch": self.current_branch,
            "current_commit": self.current_commit,
            "last_indexed_commit": self.last_indexed_commit,
            "index_path": self.index_path,
            "remediation": self.remediation,
            "coverage": self.coverage,
            "rebuild": self.rebuild,
        }


def readiness_queryable(readiness: Any) -> bool:
    """``readiness.queryable``, falling back to ``ready`` for duck-typed readiness objects."""
    return bool(getattr(readiness, "queryable", getattr(readiness, "ready", False)))


def readiness_serving_stale(readiness: Any) -> bool:
    """``readiness.serving_stale``, False for duck-typed readiness objects."""
    return bool(getattr(readiness, "serving_stale", False))


@dataclass(frozen=True)
class SemanticReadiness:
    state: SemanticReadinessState
    profile_id: Optional[str] = None
    compatibility_fingerprint: Optional[str] = None
    discovered_fingerprint: Optional[str] = None
    collection_name: Optional[str] = None
    discovered_collection_name: Optional[str] = None
    vector_dimension: Optional[int] = None
    discovered_vector_dimension: Optional[int] = None
    remediation: Optional[str] = None
    evidence: Optional[dict[str, Any]] = None

    @property
    def ready(self) -> bool:
        return self.state == SemanticReadinessState.READY

    @property
    def code(self) -> Optional[str]:
        return None if self.ready else self.state.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "ready": self.ready,
            "code": self.code,
            "profile_id": self.profile_id,
            "compatibility_fingerprint": self.compatibility_fingerprint,
            "discovered_fingerprint": self.discovered_fingerprint,
            "collection_name": self.collection_name,
            "discovered_collection_name": self.discovered_collection_name,
            "vector_dimension": self.vector_dimension,
            "discovered_vector_dimension": self.discovered_vector_dimension,
            "remediation": self.remediation,
            "evidence": self.evidence,
        }


def _index_file_signature(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _index_integrity_signature(
    index_path: Path,
) -> tuple[
    tuple[int, int, int, int] | None,
    tuple[int, int, int, int] | None,
    tuple[int, int, int, int] | None,
]:
    database = _index_file_signature(index_path)
    wal = _index_file_signature(Path(f"{index_path}-wal"))
    shm = _index_file_signature(Path(f"{index_path}-shm"))
    return (database, wal, shm)


_IndexSignature = tuple[
    tuple[int, int, int, int] | None,
    tuple[int, int, int, int] | None,
    tuple[int, int, int, int] | None,
]
_HEALTHY_INDEX_CACHE_SIZE = 256
_healthy_index_cache: OrderedDict[tuple[str, _IndexSignature], None] = OrderedDict()
_healthy_index_cache_lock = threading.Lock()


def _inspect_index_uncached(index_path: Path) -> Optional[RepositoryReadinessState]:
    required_tables = {
        "schema_version",
        "repositories",
        "files",
        "symbols",
        "code_chunks",
        "chunk_summaries",
    }
    try:
        with closing(sqlite3.connect(index_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            integrity = conn.execute("PRAGMA quick_check").fetchone()
            if not integrity or integrity[0] != "ok":
                return RepositoryReadinessState.CORRUPT_SQLITE
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
            tables = {str(row[0]) for row in rows}
            if not required_tables.issubset(tables):
                return RepositoryReadinessState.MISSING_SCHEMA
            count = conn.execute(
                "SELECT COUNT(*) FROM files WHERE is_deleted = 0 OR is_deleted IS NULL"
            ).fetchone()
            if not count or int(count[0]) == 0:
                return RepositoryReadinessState.INDEX_EMPTY
            # CHUNKERSAFE Lane A: a half-rebuilt or mixed-scheme code_chunks table
            # passes the table-presence check but is not query-safe. Report a
            # non-ready state so the guard trip is visible at the readiness surface.
            scheme_status, _marker, _target = evaluate_chunk_scheme(conn)
            if scheme_status == "rebuilding":
                return RepositoryReadinessState.INDEX_REBUILDING
            if scheme_status in ("mismatch", "missing_marker"):
                return RepositoryReadinessState.SCHEME_MISMATCH
    except sqlite3.OperationalError as exc:
        # A "database is locked"/"database is busy" OperationalError is a
        # concurrent-writer contention signal over a busy-but-HEALTHY index, not
        # on-disk corruption. Classify it distinctly (and BEFORE the DatabaseError
        # catch-all, since OperationalError subclasses DatabaseError) so a
        # transient lock is never reported as CORRUPT_SQLITE and never triggers a
        # destructive quarantine/reindex. Any other OperationalError falls through
        # to the corruption fail-closed default.
        message = str(exc).lower()
        if "database is locked" in message or "database is busy" in message or "locked" in message:
            return RepositoryReadinessState.INDEX_LOCKED
        return RepositoryReadinessState.CORRUPT_SQLITE
    except sqlite3.DatabaseError:
        return RepositoryReadinessState.CORRUPT_SQLITE
    return None


def _inspect_index_snapshot(
    index_path: str,
    signature: _IndexSignature,
) -> Optional[RepositoryReadinessState]:
    key = (index_path, signature)
    with _healthy_index_cache_lock:
        if key in _healthy_index_cache:
            _healthy_index_cache.move_to_end(key)
            return None

    result = _inspect_index_uncached(Path(index_path))
    if result is not None:
        return result

    with _healthy_index_cache_lock:
        stale_keys = [
            cached_key for cached_key in _healthy_index_cache if cached_key[0] == index_path
        ]
        for stale_key in stale_keys:
            _healthy_index_cache.pop(stale_key, None)
        _healthy_index_cache[key] = None
        while len(_healthy_index_cache) > _HEALTHY_INDEX_CACHE_SIZE:
            _healthy_index_cache.popitem(last=False)
    return None


_coverage_marker_cache: OrderedDict[tuple[str, _IndexSignature], Optional[dict]] = OrderedDict()
_coverage_marker_cache_lock = threading.Lock()
_UNREAD = object()


def _read_coverage_marker(index_path: Path) -> Any:
    """Return the generation's grammar-degradation marker, cached by file signature.

    Returns ``_UNREAD`` when the database cannot be read, so the caller reports
    unknown coverage instead of complete.
    """
    key = (str(index_path), _index_integrity_signature(index_path))
    with _coverage_marker_cache_lock:
        if key in _coverage_marker_cache:
            _coverage_marker_cache.move_to_end(key)
            return _coverage_marker_cache[key]
    try:
        with closing(sqlite3.connect(index_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            marker = read_coverage_marker(conn)
    except sqlite3.Error, OSError, ValueError:
        return _UNREAD
    with _coverage_marker_cache_lock:
        for stale in [cached for cached in _coverage_marker_cache if cached[0] == key[0]]:
            _coverage_marker_cache.pop(stale, None)
        _coverage_marker_cache[key] = marker
        while len(_coverage_marker_cache) > _HEALTHY_INDEX_CACHE_SIZE:
            _coverage_marker_cache.popitem(last=False)
    return marker


def published_grammar_degradation(index_path: Optional[Path]) -> Optional[dict]:
    """Return a published index's grammar-degradation marker (cached).

    None when coverage is complete or the index cannot be read.
    """
    if index_path is None or not Path(index_path).exists():
        return None
    marker = _read_coverage_marker(Path(index_path))
    return None if marker is _UNREAD else marker


def published_semantic_incomplete(index_path: Path) -> Optional[dict]:
    """Return a published index's semantic-incomplete marker, or None.

    Reads the file directly: the marker is written before publication and
    never changes afterwards.
    """
    try:
        with closing(sqlite3.connect(index_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return read_semantic_incomplete(conn)
    except sqlite3.Error, OSError, ValueError:
        return None


_UNPARSED_REMEDIATION = (
    "Some files could not be parsed. Their text is searchable, but their symbols and "
    "their semantic search results are missing or incomplete, so read these files "
    "directly. They are tried again when they change, on a full rebuild "
    "(`mcp-index repository sync --force-full`) and after an upgrade."
)

_OLD_NAMES_REMEDIATION = (
    "An older version may have stored some Rust, Swift, Kotlin, C#, Java, Dart and C/C++ symbols wrongly "
    "or not at all, so `symbol_lookup` can miss them or give a wrong kind or line. The next sync reads "
    "these files again."
)
_SYNC_OLD_NAMES = (
    "Run `mcp-index repository sync`. A running server does it by itself, but not after a "
    "failed or interrupted build."
)
_BUILD_RUNNING = (
    "An index build for the current commit is running. Wait for it to finish; "
    "do not start another one."
)


def coverage_from_marker(marker: Optional[dict], root: Optional[Path] = None) -> dict[str, Any]:
    """Build the readiness ``coverage`` object from a degradation marker.

    ``recoverable`` is true when every left-out language can be parsed now,
    so the next sync re-indexes those files. It reads the grammar set the
    process last loaded and never re-reads the cache itself: the ref poller
    and sync do that.

    Files that could not be parsed add ``incomplete_files`` and
    ``incomplete_file_count`` (#208). The list has a limit, and leaves out files
    outside ``MCP_ALLOWED_ROOTS``, like every answer; ``root`` is the checkout.
    Files with old symbol names add ``old_name_file_count`` (#218). Packages that
    left-out languages lacked add ``missing_extras`` (#233).
    """
    if not marker:
        return {"state": COVERAGE_COMPLETE}
    from mcp_server.plugins.plugin_factory import PluginFactory
    from mcp_server.utils import grammar_cache

    entries = marker.get("languages") or {}
    languages = sorted(entries)
    missing, extras = PluginFactory.split_missing(
        name for entry in entries.values() for name in entry["grammars"]
    )
    deferred = sum(entry["deferred_files"] for entry in entries.values())
    unreadable = bool(marker.get("unreadable"))
    unparsed = marker.get("files") or []
    old_names = marker.get("old_names") or {}
    retry = bool(files_to_retry(marker))
    recoverable = (
        not unreadable
        and (bool(languages) or retry)
        and not grammar_cache.unavailable_languages(languages, refresh=False)
    )
    if unreadable:
        remediation = (
            "This index records left-out languages in a format this version cannot "
            f"read; run {REINDEX} to rebuild it."
        )
    elif not languages:
        remediation = _UNPARSED_REMEDIATION if unparsed else ""
    elif recoverable:
        remediation = (
            f"The missing {'packages' if extras else 'grammars'} now load; the next sync or "
            "reindex indexes the deferred files."
        )
    elif extras:
        remediation = (
            "Files in these languages are not indexed and never appear in results. "
            f"{PluginFactory.missing_advice([*missing, *extras])} The next sync then indexes them."
        )
    else:
        remediation = (
            "Files in these languages are not indexed and never appear in results. Run "
            "`mcp-index grammars prefetch` as the service user (or set "
            "TREE_SITTER_LANGUAGE_PACK_LIBS_DIR); the next sync then indexes them."
        )
    if languages and unparsed:
        remediation = f"{remediation} {_UNPARSED_REMEDIATION}"
    if old_names:
        remediation = f"{remediation} {_OLD_NAMES_REMEDIATION} {_SYNC_OLD_NAMES}".strip()
    coverage: dict[str, Any] = {
        "state": COVERAGE_DEGRADED,
        "unavailable_languages": languages,
        "missing_grammars": missing,
        "deferred_files": deferred,
        "recoverable": recoverable,
        "remediation": remediation,
    }
    if extras:
        coverage["missing_extras"] = extras
    if unreadable:
        coverage["unreadable"] = True
    if unparsed:
        coverage["incomplete_file_count"] = len(unparsed)
        coverage["incomplete_files"] = [
            {"file": entry["path"], "language": entry["language"], "reason": entry["reason"]}
            for entry in unparsed
            if may_show(entry["path"], root)
        ][:_LISTED_FILES]
    if old_names:
        coverage["old_name_file_count"] = len(old_names)
    return coverage


def coverage_note(coverage: dict[str, Any]) -> str:
    """Say in a sentence or two what a degraded index lacks."""
    unparsed = coverage.get("incomplete_file_count") or 0
    old_names = coverage.get("old_name_file_count") or 0
    languages = ", ".join(coverage.get("unavailable_languages") or [])
    extras = ", ".join(coverage.get("missing_extras") or [])
    parts = []
    if languages or not (unparsed or old_names):
        reason = "their tree-sitter grammars are unavailable"
        if extras:
            reason = f"{reason} or " if coverage.get("missing_grammars") else ""
            reason += f"a package is not installed ({extras})"
            languages += f" ({coverage.get('deferred_files')} file(s))"
        parts.append(
            f"files in {languages or 'unknown'} are not indexed because "
            f"{reason}, so results never include them."
        )
    if unparsed:
        files = [item["file"] for item in coverage.get("incomplete_files") or []]
        parts.append(unparsed_note(files, unparsed))
    if old_names:
        parts.append(
            f"an older version may have stored wrong or incomplete symbols for {old_names} Rust, "
            "Swift, Kotlin, C#, Java, Dart or C/C++ file(s), so symbol lookup can miss them or give a wrong kind or "
            "line until the next sync."
        )
    return "Index coverage is degraded: " + " Also, ".join(parts)


def unparsed_note(files: Sequence[str], count: int) -> str:
    names = shown_names(files, count)
    return (
        f"{count} file(s) could not be parsed{f' ({names})' if names else ''}. Text search "
        "covers them, but their symbols and semantic search results are missing or incomplete."
    )


def classify_coverage(
    index_path: Optional[Path], root: Optional[Path] = None
) -> Optional[dict[str, Any]]:
    """Return the coverage object for a published index (None if unreadable)."""
    if index_path is None or not index_path.exists():
        return None
    marker = _read_coverage_marker(index_path)
    if marker is _UNREAD:
        return None
    return coverage_from_marker(marker, root)


def _clear_index_inspection_cache() -> None:
    with _healthy_index_cache_lock:
        _healthy_index_cache.clear()
    with _coverage_marker_cache_lock:
        _coverage_marker_cache.clear()


def recorded_refusal(repo_info: Any) -> Optional[str]:
    """What to change first if the last build that ended by itself refused unparsed files.

    The error stays on record if the next build is killed; one that publishes clears it.
    """
    if getattr(repo_info, "staleness_reason", None) not in {
        "index_publication_pending",
        "partial_index_failure",
    }:
        return None
    return refusal_advice(getattr(repo_info, "last_sync_error", None))


class ReadinessClassifier:
    """Classify registered and arbitrary repository paths without mutating state."""

    @classmethod
    def classify_registered(
        cls,
        repo_info: Any,
        requested_path: Optional[Path] = None,
        indexing_active: bool = False,
    ) -> RepositoryReadiness:
        registered_path = Path(repo_info.path).resolve(strict=False)
        index_path = (
            Path(repo_info.index_path).resolve(strict=False) if repo_info.index_path else None
        )
        cached_branch = getattr(repo_info, "current_branch", None)
        cached_commit = getattr(repo_info, "current_commit", None)
        live_branch, live_commit, tracked_tree_clean = _git_state(registered_path)
        live_git_required = bool(
            live_commit
            or (
                getattr(repo_info, "git_common_dir", None)
                and isinstance(cached_commit, str)
                and len(cached_commit) in {40, 64}
                and all(char in "0123456789abcdef" for char in cached_commit.lower())
            )
        )
        if live_git_required:
            current_branch = live_branch
            current_commit = live_commit
        else:
            current_branch = cached_branch or live_branch
            current_commit = cached_commit or live_commit
        tracked_branch = getattr(repo_info, "tracked_branch", None)
        last_indexed_commit = getattr(repo_info, "last_indexed_commit", None)
        staleness_reason = getattr(repo_info, "staleness_reason", None)

        state = RepositoryReadinessState.READY
        remediation = None
        coverage = None
        rebuild = None
        build_refused = False
        if staleness_reason == "index_publication_pending":
            # The published generation is untouched until the publish swap, so
            # it may keep serving while the build's owner is alive (#145) and
            # that build targets the checkout as it is now: HEAD is the build's
            # commit and the tracked tree is clean. A dead owner, a HEAD that
            # moved away from the target, or tracked edits leave the
            # fail-closed missing_provenance below.
            owner = live_rebuild_owner(
                registered_path,
                registration_id=getattr(repo_info, "registration_id", None),
                published_generation=getattr(repo_info, "index_generation", None),
            )
            if (
                owner is not None
                and current_commit
                and owner.get("target_commit") == current_commit
                and tracked_tree_clean
            ):
                if names_index_file(owner, repo_info):
                    staleness_reason = None
                # Else the index was refused before the build, and stays refused.
                rebuild = {
                    "in_progress": True,
                    "target_commit": owner.get("target_commit"),
                    "started_at": owner.get("started_at"),
                }
            elif owner is None and kept_index(repo_info):
                # The dead build never touched the published generation, so it
                # is judged by its own commit: current text stays in service.
                staleness_reason = None
        elif failed_build_kept_index(repo_info):
            # Nor did this failed one. Status still names the failure.
            staleness_reason = None

        if live_git_required and (current_branch is None or current_commit is None):
            state = RepositoryReadinessState.UNREGISTERED_REPOSITORY
            remediation = "Restore the registered Git checkout or register an available repository."
        elif indexing_active or staleness_reason == "index_building":
            state = RepositoryReadinessState.INDEX_BUILDING
            remediation = "Wait for indexing to finish, then retry the request."
        elif tracked_branch and current_branch and tracked_branch != current_branch:
            state = RepositoryReadinessState.WRONG_BRANCH
            remediation = (
                f"Switch to the tracked branch '{tracked_branch}' or register the intended "
                "repository path."
            )
        elif index_path is None or not index_path.exists():
            state = RepositoryReadinessState.MISSING_INDEX
            remediation = f"Run {REINDEX} or pull the latest artifact for this repository."
        else:
            db_state = cls._inspect_index(index_path)
            if db_state not in {
                RepositoryReadinessState.INDEX_LOCKED,
                RepositoryReadinessState.CORRUPT_SQLITE,
                RepositoryReadinessState.MISSING_SCHEMA,
            }:
                coverage = classify_coverage(index_path, registered_path)

            if db_state == RepositoryReadinessState.INDEX_LOCKED:
                state = RepositoryReadinessState.INDEX_LOCKED
                remediation = (
                    "The index is temporarily locked by a concurrent writer; the "
                    "index is healthy -- retry the query shortly (do not reindex)."
                )
            elif db_state == RepositoryReadinessState.CORRUPT_SQLITE:
                state = RepositoryReadinessState.CORRUPT_SQLITE
                remediation = (
                    f"Run {REINDEX} to quarantine the corrupt bytes and rebuild the index."
                )
            elif db_state == RepositoryReadinessState.MISSING_SCHEMA:
                state = RepositoryReadinessState.MISSING_SCHEMA
                remediation = f"Run {REINDEX} to quarantine the incomplete schema and rebuild it."
            elif db_state == RepositoryReadinessState.INDEX_REBUILDING:
                state = RepositoryReadinessState.INDEX_REBUILDING
                remediation = (
                    "A chunk-scheme rebuild is in progress; wait for it to finalize "
                    f"or resume {REINDEX} before querying code chunks."
                )
            elif db_state == RepositoryReadinessState.SCHEME_MISMATCH:
                state = RepositoryReadinessState.SCHEME_MISMATCH
                remediation = (
                    "The chunk-identity scheme is incompatible with the installed "
                    f"chunker; run {REINDEX} to rebuild the index under the current scheme."
                )
            elif staleness_reason in {"index_publication_pending", "partial_index_failure"}:
                state = RepositoryReadinessState.MISSING_PROVENANCE
                remediation = (
                    f"Run {REINDEX} to quarantine the interrupted generation and rebuild it."
                )
            elif db_state == RepositoryReadinessState.INDEX_EMPTY:
                state = RepositoryReadinessState.INDEX_EMPTY
                remediation = f"Run {REINDEX} to populate the repository index."
            elif last_indexed_commit is None or not str(last_indexed_commit).strip():
                state = RepositoryReadinessState.MISSING_PROVENANCE
                remediation = f"Run {REINDEX} to quarantine the unproven index and rebuild it."
            elif current_commit and last_indexed_commit and current_commit != last_indexed_commit:
                state = RepositoryReadinessState.STALE_COMMIT
                remediation = (
                    "Run `mcp-index repository sync` to update the repository index to the "
                    "current commit. If it fails, fix the cause and run it again."
                )
            elif live_git_required and not tracked_tree_clean:
                state = RepositoryReadinessState.STALE_COMMIT
                remediation = f"{SETTLE_EDITS} before querying the committed index."
                build_refused = True

        if remediation and state in SETTLED_BY_A_BUILD and not (rebuild or build_refused):
            if indexing_disabled(registered_path):
                remediation = indexing_disabled_message(registered_path)
                build_refused = True
            elif live_git_required and not tracked_tree_clean:
                remediation = f"{SETTLE_EDITS} first. {remediation}"
                build_refused = True

        if rebuild and state in SETTLED_BY_A_BUILD:
            remediation = _BUILD_RUNNING
        elif remediation and (refused := recorded_refusal(repo_info)):
            if state in SETTLED_BY_A_BUILD:
                # A build alone would fail again, so this comes before any advice to build.
                remediation = f"{refused} {remediation}"
                build_refused = True
            else:
                remediation = f"{remediation} {refused}"

        if coverage and coverage.get("old_name_file_count"):
            # Say first what keeps the sync from running, or from succeeding.
            obstacles = [
                recorded_refusal(repo_info),
                indexing_disabled(registered_path) and indexing_disabled_message(registered_path),
                live_git_required and not tracked_tree_clean and f"{SETTLE_EDITS}.",
            ]
            advice = " ".join(obstacle for obstacle in obstacles if obstacle)
            if rebuild:
                advice = _BUILD_RUNNING
            elif advice:
                advice = f"{advice} Then run `mcp-index repository sync`."
            if advice:
                coverage["remediation"] = coverage["remediation"].replace(_SYNC_OLD_NAMES, advice)

        return RepositoryReadiness(
            state=state,
            repository_id=getattr(repo_info, "repository_id", None),
            repository_name=getattr(repo_info, "name", None),
            registered_path=str(registered_path),
            requested_path=(
                str(Path(requested_path).resolve(strict=False)) if requested_path else None
            ),
            tracked_branch=tracked_branch,
            current_branch=current_branch,
            current_commit=current_commit,
            last_indexed_commit=last_indexed_commit,
            index_path=str(index_path) if index_path else None,
            remediation=remediation,
            coverage=coverage,
            rebuild=rebuild,
            build_refused=build_refused,
        )

    @classmethod
    def classify_current(
        cls,
        registry: Any,
        repo_info: Any,
        requested_path: Optional[Path] = None,
        indexing_active: bool = False,
    ) -> tuple[Any, RepositoryReadiness]:
        """Classify an entry of ``registry``; return the entry that was judged, too.

        A build can end, or the next one begin, after the entry was read and
        before the build record is. The two then do not belong together. So
        before an entry that a build has marked is refused, the entry and git
        are read again and judged once more; that answer stands.
        """
        readiness = cls.classify_registered(repo_info, requested_path, indexing_active)
        if readiness.queryable or not getattr(repo_info, "staleness_reason", None):
            return repo_info, readiness
        current = registry.get(repo_info.repository_id)
        if current is None or current.registration_id != repo_info.registration_id:
            return repo_info, readiness
        with fresh_readiness():
            return current, cls.classify_registered(current, requested_path, indexing_active)

    @classmethod
    def classify_path(
        cls,
        registry: Any,
        selector: str | Path,
        indexing_active: bool = False,
    ) -> RepositoryReadiness:
        selector_str = str(selector)

        # 1. Exact ID match
        id_matches = [repo for repo in registry.list_all() if repo.repository_id == selector_str]
        if len(id_matches) > 1:
            return RepositoryReadiness(
                state=RepositoryReadinessState.AMBIGUOUS_SELECTOR,
                requested_path=selector_str,
                remediation="Ambiguous selector: matches multiple repository IDs.",
            )
        if len(id_matches) == 1:
            return cls.classify_current(registry, id_matches[0], None, indexing_active)[1]

        # 2. Exact registered name match
        name_matches = [repo for repo in registry.list_all() if repo.name == selector_str]
        if len(name_matches) > 1:
            return RepositoryReadiness(
                state=RepositoryReadinessState.AMBIGUOUS_SELECTOR,
                requested_path=selector_str,
                remediation="Ambiguous selector: matches multiple repository names.",
            )
        if len(name_matches) == 1:
            return cls.classify_current(registry, name_matches[0], None, indexing_active)[1]

        # 3. Path-based matching
        is_path_like = (
            isinstance(selector, Path)
            or Path(selector_str).expanduser().exists()
            or any(sep in selector_str for sep in (os.path.sep, "/"))
            or selector_str.startswith(".")
            or selector_str.startswith("~")
        )

        resolved_path = None
        if is_path_like:
            p = Path(selector).expanduser()
            if p.is_absolute():
                resolved_path = p.resolve()
            else:
                # Relative path: only resolve if it exists. No CWD fallback for nonexistent relative paths/names.
                if (Path.cwd() / p).exists() or p.exists():
                    resolved_path = p.resolve()
                else:
                    resolved_path = None

        if resolved_path is None:
            return RepositoryReadiness(
                state=RepositoryReadinessState.UNREGISTERED_REPOSITORY,
                requested_path=selector_str,
                remediation="Register this repository path before querying it.",
            )

        # Fast-path for exact registered path
        repo_id = registry.find_by_path(resolved_path)
        if repo_id:
            repo_info = registry.get(repo_id)
            if repo_info is not None:
                return cls.classify_current(registry, repo_info, resolved_path, indexing_active)[1]

        git_root = _find_git_root(resolved_path)
        if git_root is None:
            return RepositoryReadiness(
                state=RepositoryReadinessState.UNREGISTERED_REPOSITORY,
                requested_path=str(resolved_path),
                remediation="Register this repository path before querying it.",
            )

        # Fast-path for exact registered path on git_root
        repo_id = registry.find_by_path(git_root)
        if repo_id:
            repo_info = registry.get(repo_id)
            if repo_info is not None:
                return cls.classify_current(registry, repo_info, resolved_path, indexing_active)[1]

        try:
            git_common_dir = compute_repo_id(git_root).git_common_dir
        except Exception:
            git_common_dir = None

        exact_matches = []
        worktree_matches = []
        for repo in registry.list_all():
            reg_path = Path(repo.path).resolve()
            if git_root == reg_path:
                exact_matches.append(repo)
            else:
                if repo.git_common_dir and git_common_dir:
                    if Path(repo.git_common_dir).resolve() == Path(git_common_dir).resolve():
                        worktree_matches.append(repo)

        if exact_matches:
            if len(exact_matches) > 1:
                return RepositoryReadiness(
                    state=RepositoryReadinessState.AMBIGUOUS_SELECTOR,
                    requested_path=str(resolved_path),
                    remediation="Ambiguous path selector: matches multiple registered repositories.",
                )
            match = exact_matches[0]
            return cls.classify_current(registry, match, resolved_path, indexing_active)[1]
        elif worktree_matches:
            return cls._unsupported_worktree(worktree_matches[0], resolved_path)
        else:
            return RepositoryReadiness(
                state=RepositoryReadinessState.UNREGISTERED_REPOSITORY,
                requested_path=str(resolved_path),
                remediation="Register this repository path before querying it.",
            )

    @classmethod
    def classify_semantic_registered(
        cls,
        repo_info: Any,
        sqlite_store: Any,
    ) -> SemanticReadiness:
        """Classify semantic evidence, naming the last semantic failure if one is recorded."""
        readiness = cls._classify_semantic_evidence(repo_info, sqlite_store)
        getter = getattr(sqlite_store, "get_semantic_incomplete", None)
        try:
            marker = getter() if callable(getter) and readiness.profile_id is not None else None
        except Exception:
            # Fail closed: a marker may be there.
            return replace(
                readiness,
                state=(
                    SemanticReadinessState.VECTORS_MISSING if readiness.ready else readiness.state
                ),
                remediation=(
                    "The index could not be read, so it is not known whether the last semantic "
                    "update finished. Resolve the index problem first."
                ),
            )
        switched_off = (
            _summaries_off_reason(readiness.profile_id)
            if readiness.state is SemanticReadinessState.SUMMARIES_MISSING
            else None
        )
        if switched_off:
            readiness = replace(readiness, remediation=switched_off)
        if not isinstance(marker, dict):
            return readiness
        return replace(
            readiness,
            # The recorded failure wins over evidence that looks complete.
            state=(SemanticReadinessState.VECTORS_MISSING if readiness.ready else readiness.state),
            remediation=switched_off
            or (
                "The last semantic update did not finish "
                f"({marker['stage']}: {marker['error']}). Fix the cause, then run "
                "`mcp-index repository sync`; the next index update also retries it. If the "
                "cause is fixed and the problem remains, add --force-full to rebuild all "
                "vectors. For text search only, set SEMANTIC_SEARCH_ENABLED=false."
            ),
            evidence={
                **(readiness.evidence or {}),
                "last_failure": {"stage": marker["stage"], "error": marker["error"]},
            },
        )

    @classmethod
    def _classify_semantic_evidence(
        cls,
        repo_info: Any,
        sqlite_store: Any,
    ) -> SemanticReadiness:
        profile = _current_semantic_profile()
        if profile is None:
            return SemanticReadiness(
                state=SemanticReadinessState.ENRICHMENT_UNAVAILABLE,
                remediation=_profile_off_reason()
                or "Configure a semantic profile before treating semantic search as ready.",
            )

        metadata_root = Path(repo_info.path)
        expected_collection = _profile_collection_name(profile)
        generation = getattr(repo_info, "index_generation", None)
        if generation:
            from ..artifacts.semantic_namespace import SemanticNamespaceResolver
            from ..utils.semantic_indexer_registry import SemanticIndexerRegistry

            metadata_root = SemanticIndexerRegistry.generation_root(repo_info)
            expected_collection = SemanticNamespaceResolver().resolve_collection_name(
                repo_identifier=repo_info.repo_id,
                profile_id=profile.profile_id,
                lineage_id=metadata_root.name,
            )
        metadata = _load_index_metadata(metadata_root)
        evidence = _semantic_evidence(sqlite_store, profile.profile_id, expected_collection)
        metadata_profile = _current_profile_metadata(metadata, profile.profile_id)
        discovered_fingerprint = _metadata_fingerprint(metadata_profile)
        discovered_collection = _metadata_string(metadata_profile, "collection_name")
        discovered_dimension = _metadata_int(metadata_profile, "model_dimension")
        remediation = "Run semantic summary/vector generation for the current profile before semantic queries."

        if evidence is None:
            return SemanticReadiness(
                state=SemanticReadinessState.ENRICHMENT_UNAVAILABLE,
                profile_id=profile.profile_id,
                compatibility_fingerprint=profile.compatibility_fingerprint,
                collection_name=expected_collection,
                vector_dimension=profile.vector_dimension,
                remediation="Semantic evidence tables are unavailable; repair the local index store.",
            )

        if int(evidence["missing_summaries"]) > 0:
            return SemanticReadiness(
                state=SemanticReadinessState.SUMMARIES_MISSING,
                profile_id=profile.profile_id,
                compatibility_fingerprint=profile.compatibility_fingerprint,
                collection_name=expected_collection,
                vector_dimension=profile.vector_dimension,
                remediation=remediation,
                evidence=evidence,
            )

        if int(evidence["missing_vectors"]) > 0 or int(evidence["vector_link_count"]) == 0:
            return SemanticReadiness(
                state=SemanticReadinessState.VECTORS_MISSING,
                profile_id=profile.profile_id,
                compatibility_fingerprint=profile.compatibility_fingerprint,
                collection_name=expected_collection,
                vector_dimension=profile.vector_dimension,
                remediation=remediation,
                evidence=evidence,
            )

        if discovered_dimension is not None and discovered_dimension != profile.vector_dimension:
            return SemanticReadiness(
                state=SemanticReadinessState.VECTOR_DIMENSION_MISMATCH,
                profile_id=profile.profile_id,
                compatibility_fingerprint=profile.compatibility_fingerprint,
                discovered_fingerprint=discovered_fingerprint,
                collection_name=expected_collection,
                discovered_collection_name=discovered_collection,
                vector_dimension=profile.vector_dimension,
                discovered_vector_dimension=discovered_dimension,
                remediation="Rebuild semantic vectors with the current embedding dimension.",
                evidence=evidence,
            )

        if (
            expected_collection
            and discovered_collection
            and expected_collection != discovered_collection
        ) or int(evidence["collection_mismatches"]) > 0:
            return SemanticReadiness(
                state=SemanticReadinessState.PROFILE_MISMATCH,
                profile_id=profile.profile_id,
                compatibility_fingerprint=profile.compatibility_fingerprint,
                discovered_fingerprint=discovered_fingerprint,
                collection_name=expected_collection,
                discovered_collection_name=discovered_collection,
                vector_dimension=profile.vector_dimension,
                discovered_vector_dimension=discovered_dimension,
                remediation="Rebuild semantic vectors so the current profile and collection agree.",
                evidence=evidence,
            )

        if (
            metadata_profile is None
            or (
                discovered_fingerprint
                and discovered_fingerprint != profile.compatibility_fingerprint
            )
            or (
                generation
                and (
                    discovered_fingerprint != profile.compatibility_fingerprint
                    or discovered_dimension != profile.vector_dimension
                    or discovered_collection != expected_collection
                )
            )
        ):
            return SemanticReadiness(
                state=SemanticReadinessState.SEMANTIC_STALE,
                profile_id=profile.profile_id,
                compatibility_fingerprint=profile.compatibility_fingerprint,
                discovered_fingerprint=discovered_fingerprint,
                collection_name=expected_collection,
                discovered_collection_name=discovered_collection,
                vector_dimension=profile.vector_dimension,
                discovered_vector_dimension=discovered_dimension,
                remediation="Semantic summaries/vectors are stale for the current profile; rebuild them.",
                evidence=evidence,
            )

        return SemanticReadiness(
            state=SemanticReadinessState.READY,
            profile_id=profile.profile_id,
            compatibility_fingerprint=profile.compatibility_fingerprint,
            discovered_fingerprint=discovered_fingerprint,
            collection_name=expected_collection,
            discovered_collection_name=discovered_collection,
            vector_dimension=profile.vector_dimension,
            discovered_vector_dimension=discovered_dimension,
            evidence=evidence,
        )

    @classmethod
    def _unsupported_worktree(cls, repo_info: Any, requested_path: Path) -> RepositoryReadiness:
        return RepositoryReadiness(
            state=RepositoryReadinessState.UNSUPPORTED_WORKTREE,
            repository_id=getattr(repo_info, "repository_id", None),
            repository_name=getattr(repo_info, "name", None),
            registered_path=str(Path(repo_info.path).resolve(strict=False)),
            requested_path=str(requested_path),
            tracked_branch=getattr(repo_info, "tracked_branch", None),
            current_branch=getattr(repo_info, "current_branch", None),
            current_commit=getattr(repo_info, "current_commit", None),
            last_indexed_commit=getattr(repo_info, "last_indexed_commit", None),
            index_path=str(Path(repo_info.index_path).resolve(strict=False)),
            remediation=_worktree_remediation(),
        )

    @staticmethod
    def _unregistered(requested_path: Path) -> RepositoryReadiness:
        return RepositoryReadiness(
            state=RepositoryReadinessState.UNREGISTERED_REPOSITORY,
            requested_path=str(requested_path),
            remediation="Register this repository path before querying it.",
        )

    @staticmethod
    def _inspect_index(index_path: Path) -> Optional[RepositoryReadinessState]:
        resolved = index_path.resolve(strict=False)
        return _inspect_index_snapshot(str(resolved), _index_integrity_signature(resolved))

    @staticmethod
    def clear_index_inspection_cache() -> None:
        _clear_index_inspection_cache()


def _worktree_remediation() -> str:
    return "Use the registered path or unregister it before registering another worktree."


def _find_git_root(start: Path) -> Optional[Path]:
    current = start.expanduser().resolve(strict=False)
    if current.is_file():
        current = current.parent
    top_level = _run_git(["rev-parse", "--show-toplevel"], current)
    if top_level:
        return Path(top_level).resolve(strict=False)
    is_bare = _run_git(["rev-parse", "--is-bare-repository"], current)
    if is_bare == "true":
        return current
    while True:
        if (current / ".git").exists():
            return current
        if current.parent == current:
            return None
        current = current.parent


#: Per-request git observations (Consiliency/Code-Index-MCP#145). A query
#: classifies readiness several times on its way through admission and context
#: creation; inside ``readiness_snapshot()`` each checkout's ``git status`` runs
#: once and is reused, and ``fresh_readiness()`` observes it again for the one
#: recheck after the query.
_GIT_STATE_SNAPSHOT: ContextVar[Optional[dict[str, tuple[Optional[str], Optional[str], bool]]]] = (
    ContextVar("mcp_readiness_git_snapshot", default=None)
)


@contextmanager
def readiness_snapshot():
    """Reuse one git observation per checkout for the rest of this request.

    Re-entering inside an active snapshot reuses it. Copy the context
    (``contextvars.copy_context().run``) to carry it into an executor thread.
    """
    if _GIT_STATE_SNAPSHOT.get() is not None:
        yield
        return
    token = _GIT_STATE_SNAPSHOT.set({})
    try:
        yield
    finally:
        _GIT_STATE_SNAPSHOT.reset(token)


@contextmanager
def fresh_readiness():
    """Observe git again, bypassing any active request snapshot."""
    token = _GIT_STATE_SNAPSHOT.set(None)
    try:
        yield
    finally:
        _GIT_STATE_SNAPSHOT.reset(token)


@contextmanager
def renewed_readiness_snapshot():
    """Start a new request snapshot, for a query that is run a second time."""
    with fresh_readiness(), readiness_snapshot():
        yield


def readiness_snapshot_context() -> contextvars.Context:
    """Return a copied context holding a new request snapshot.

    For request handlers that hop to an executor thread: run each step with
    ``context.run(...)`` so every classification shares one observation.
    """
    context = contextvars.copy_context()
    context.run(_GIT_STATE_SNAPSHOT.set, {})
    return context


def _git_state(path: Path) -> tuple[Optional[str], Optional[str], bool]:
    """Return HEAD, branch and tracked state, reusing the request snapshot if any."""
    snapshot = _GIT_STATE_SNAPSHOT.get()
    if snapshot is None:
        return _observe_git_state(path)
    key = str(path)
    if key not in snapshot:
        snapshot[key] = _observe_git_state(path)
    return snapshot[key]


def _observe_git_state(path: Path) -> tuple[Optional[str], Optional[str], bool]:
    """Read fresh HEAD, branch and tracked state without refreshing Git's index."""
    try:
        result = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "status",
                "--porcelain=v2",
                "--branch",
                "--no-ahead-behind",
                "--untracked-files=no",
                "--ignore-submodules=none",
                "--no-renames",
                "-z",
            ],
            cwd=path,
            capture_output=True,
            check=True,
            timeout=10,
            env=get_full_env(),
        )
    except OSError, subprocess.SubprocessError:
        # Bare repositories retain metadata resolution, never ready query admission.
        if (path / "HEAD").is_file() and (path / "objects").is_dir():
            bare_head = (
                _run_git(["rev-parse", "--is-bare-repository", "HEAD"], path) or ""
            ).splitlines()
            if len(bare_head) == 2 and bare_head[0] == "true":
                branch = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], path)
                return branch, bare_head[1], False
        return None, None, False
    branch = commit = None
    clean = True
    for record in result.stdout.split(b"\0"):
        if record.startswith(b"# branch.oid "):
            oid = record.removeprefix(b"# branch.oid ")
            if len(oid) in {40, 64} and all(char in b"0123456789abcdef" for char in oid):
                commit = oid.decode("ascii")
        elif record.startswith(b"# branch.head "):
            head = record.removeprefix(b"# branch.head ")
            if head and head != b"(detached)":
                branch = os.fsdecode(head)
        elif record and not record.startswith(b"# "):
            clean = False
    return branch, commit, clean


def _run_git(args: list[str], cwd: Path) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git"] + args,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
            env=get_full_env(),
            timeout=10,
        )
        value = result.stdout.strip()
        return value if value and value != "HEAD" else None
    except OSError, subprocess.SubprocessError:
        return None


def _current_semantic_profile() -> Any:
    try:
        from mcp_server.artifacts.semantic_profiles import SemanticProfileRegistry
        from mcp_server.config.settings import get_settings

        settings = get_settings()
        if not settings.semantic_search_enabled:
            return None

        registry = SemanticProfileRegistry.from_raw(
            settings.get_semantic_profiles_config(),
            settings.get_semantic_default_profile(),
            tool_version=settings.app_version,
        )
        return registry.get()
    except Exception:
        return None


def _profile_off_reason() -> Optional[str]:
    """Say that the semantic profile in use is switched off, if it is."""
    try:
        from mcp_server.config.settings import get_settings, profile_off_reason

        settings = get_settings()
        if not settings.semantic_search_enabled:
            return None
        profile_id = settings.get_semantic_default_profile()
        return profile_off_reason(profile_id, settings.get_semantic_profiles_config()[profile_id])
    except Exception:
        return None


def _load_index_metadata(repo_root: Path) -> dict[str, Any]:
    metadata_path = repo_root / ".index_metadata.json"
    if not metadata_path.exists():
        return {}
    try:
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _summaries_off_reason(profile_id: Optional[str]) -> Optional[str]:
    """Say that the profile switches summaries off, if it does."""
    try:
        from mcp_server.config.settings import reload_settings, summaries_off_reason

        settings = reload_settings()
        if profile_id not in settings.get_semantic_profiles_config():
            return None  # Not switched off, so a recorded failure says more.
        config = settings.get_profile_summarization_config(str(profile_id))
        return summaries_off_reason({**config, "profile_id": profile_id})
    except Exception:
        return None


def _semantic_evidence(
    sqlite_store: Any,
    profile_id: str,
    expected_collection: Optional[str],
) -> Optional[dict[str, Any]]:
    getter = getattr(sqlite_store, "get_semantic_readiness_evidence", None)
    if not callable(getter):
        return None
    try:
        from mcp_server.config.settings import reload_settings
        from mcp_server.indexing.summarization import ComprehensiveChunkWriter

        settings = reload_settings()
        config = settings.get_profile_summarization_config(profile_id)
        config["profile_id"] = profile_id
        fingerprint = ComprehensiveChunkWriter(
            db_path=sqlite_store.db_path,
            qdrant_client=None,
            summarization_config=config,
        )._prompt_fingerprint()
        result = getter(
            profile_id,
            collection=expected_collection,
            expected_prompt_fingerprint=fingerprint,
        )
        return result if isinstance(result, dict) else None
    except Exception:
        return None


def _current_profile_metadata(
    metadata: dict[str, Any], profile_id: str
) -> Optional[dict[str, Any]]:
    try:
        from mcp_server.artifacts.semantic_profiles import get_primary_semantic_profile_metadata
    except Exception:
        return None

    discovered_profile_id, payload = get_primary_semantic_profile_metadata(metadata)
    if payload is None:
        return None
    if discovered_profile_id == profile_id:
        return payload

    semantic_profiles = metadata.get("semantic_profiles")
    if isinstance(semantic_profiles, dict):
        candidate = semantic_profiles.get(profile_id)
        if isinstance(candidate, dict):
            return candidate
    return None


def _profile_collection_name(profile: Any) -> Optional[str]:
    metadata = getattr(profile, "build_metadata", None) or {}
    value = metadata.get("collection_name")
    return str(value).strip() if isinstance(value, str) and value.strip() else None


def _metadata_string(metadata: Optional[dict[str, Any]], key: str) -> Optional[str]:
    if not metadata:
        return None
    value = metadata.get(key)
    return str(value).strip() if isinstance(value, str) and value.strip() else None


def _metadata_int(metadata: Optional[dict[str, Any]], key: str) -> Optional[int]:
    if not metadata:
        return None
    value = metadata.get(key)
    try:
        return int(value) if value is not None else None
    except TypeError, ValueError:
        return None


def _metadata_fingerprint(metadata: Optional[dict[str, Any]]) -> Optional[str]:
    if not metadata:
        return None
    raw = metadata.get("compatibility_fingerprint") or metadata.get("compatibility_hash")
    return str(raw).strip() if isinstance(raw, str) and raw.strip() else None
