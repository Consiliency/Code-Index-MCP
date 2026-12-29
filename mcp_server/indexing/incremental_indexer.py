"""Incremental indexing based on file changes.

This module provides efficient incremental index updates by only processing
files that have changed between commits.
"""

import hashlib
import logging
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config.index_folder import keep_out_of_git
from ..core.path_resolver import PathResolver
from ..core.repo_context import RepoContext
from ..dispatcher.dispatcher_enhanced import (
    EnhancedDispatcher,
    IndexResultStatus,
    _incremental_mutation,
    is_unsupported_file_result,
)
from ..storage.sqlite_store import (
    SQLiteStore,
    _escape_like,
    assert_chunk_scheme_readable,
)
from ..storage.store_registry import StoreRegistry
from ..storage.two_phase import two_phase_commit
from ..utils.subprocess_env import get_full_env
from .change_detector import FileChange
from .checkpoint import (
    ReindexCheckpoint,
)
from .checkpoint import clear as _clear_ckpt
from .checkpoint import load as _load_ckpt
from .checkpoint import save as _save_ckpt
from .lock_registry import lock_registry
from .summary_decisions import capture_predecessor, generation

logger = logging.getLogger(__name__)

# Only needed if a blocked operation cannot create its durable marker. Public
# updates are serialized by the repository writer lock across indexer instances.
_volatile_closeouts: dict[Path, Path | None] = {}


@dataclass
class IncrementalStats:
    """Statistics for incremental update operation."""

    files_indexed: int = 0
    files_removed: int = 0
    files_moved: int = 0
    files_skipped: int = 0
    errors: int = 0
    start_time: datetime = None
    end_time: datetime = None

    def duration_seconds(self) -> float:
        """Get operation duration in seconds."""
        if self.start_time and self.end_time:
            return (self.end_time - self.start_time).total_seconds()
        return 0.0

    def total_operations(self) -> int:
        """Get total number of operations performed."""
        return self.files_indexed + self.files_removed + self.files_moved + self.files_skipped


class IncrementalIndexer:
    """Updates indexes incrementally based on file changes."""

    def __init__(
        self,
        store: SQLiteStore,
        dispatcher: Optional[EnhancedDispatcher] = None,
        repo_path: Optional[Path] = None,
        semantic_indexer: Optional[Any] = None,
        ctx: Optional[RepoContext] = None,
    ):
        self.store = store
        self.dispatcher = dispatcher
        self.ctx = ctx
        self.repo_path = repo_path or Path.cwd()
        self.path_resolver = PathResolver(self.repo_path)
        self.semantic_indexer = semantic_indexer

    def _dispatcher_ctx(self) -> RepoContext:
        if self.ctx is None:
            raise ValueError("dispatcher-backed incremental indexing requires RepoContext")
        return self.ctx

    def _get_chunk_ids_for_path(
        self, path: str, limit: Optional[int] = None, offset: int = 0
    ) -> List[str]:
        """Get indexed chunk ids for a relative repository path."""
        relative_path = self.path_resolver.normalize_path(self.repo_path / path)
        repo_id = self._get_repository_id()

        with self.store._get_connection() as conn:
            # CHUNKERSAFE Lane A: refuse to hand back chunk ids read across an
            # incompatible/rebuilding code_chunks scheme (fail closed).
            assert_chunk_scheme_readable(conn)
            cursor = conn.execute(
                "SELECT id FROM files WHERE relative_path = ? AND repository_id = ?",
                (relative_path, repo_id),
            )
            row = cursor.fetchone()
            if not row:
                return []

            file_id = row[0]
            if limit is not None:
                cursor = conn.execute(
                    "SELECT chunk_id FROM code_chunks WHERE file_id = ? LIMIT ? OFFSET ?",
                    (file_id, limit, offset),
                )
            else:
                cursor = conn.execute(
                    "SELECT chunk_id FROM code_chunks WHERE file_id = ?",
                    (file_id,),
                )
            chunk_ids = [record[0] for record in cursor.fetchall()]
            if not chunk_ids:
                return []

            like_clauses = " OR ".join(["chunk_id LIKE ? ESCAPE '\\'"] * len(chunk_ids))
            params = [f"{_escape_like(chunk_id)}:part:%" for chunk_id in chunk_ids]
            cursor = conn.execute(
                f"SELECT chunk_id FROM semantic_points WHERE {like_clauses}",
                params,
            )
            derived_chunk_ids = [record[0] for record in cursor.fetchall()]

            file_summary_ids: List[str] = []
            if self.semantic_indexer is not None:
                file_summary_chunk_id = f"{relative_path}:file-summary"
                cursor = conn.execute(
                    "SELECT chunk_id FROM semantic_points WHERE profile_id = ? AND chunk_id = ?",
                    (
                        self.semantic_indexer.semantic_profile.profile_id,
                        file_summary_chunk_id,
                    ),
                )
                file_summary_ids = [record[0] for record in cursor.fetchall()]

            return chunk_ids + derived_chunk_ids + file_summary_ids

    def _semantic_summary_contract(self) -> Optional[Dict[str, Any]]:
        if self.semantic_indexer is None:
            return None
        if self.dispatcher is not None:
            try:
                contract = self.dispatcher.get_semantic_summary_contract(self._dispatcher_ctx())
                if contract is not None:
                    return contract
            except Exception:
                logger.debug(
                    "Falling back to local semantic summary contract lookup", exc_info=True
                )

        try:
            from ..config.settings import reload_settings
            from ..indexing.summarization import ComprehensiveChunkWriter

            settings = reload_settings()
            profile_id = settings.get_semantic_default_profile()
            summarization_config = settings.get_profile_summarization_config(profile_id)
            summarization_config["profile_id"] = profile_id
            writer = ComprehensiveChunkWriter(
                db_path=self.store.db_path,
                qdrant_client=None,
                summarization_config=summarization_config,
            )
            return {
                "profile_id": summarization_config.get("profile_id"),
                "prompt_fingerprint": writer._prompt_fingerprint(),
            }
        except Exception:
            logger.debug("Unable to resolve semantic summary contract", exc_info=True)
            return None

    def _plan_semantic_invalidation(
        self,
        path: str,
        *,
        new_path: Optional[str] = None,
        preserve_matching_summaries: bool = False,
        repository_id: int | None = None,
    ) -> Dict[str, Any]:
        contract = self._semantic_summary_contract() or {}
        return self.store.plan_semantic_invalidation(
            path,
            repository_id if repository_id is not None else self._get_repository_id(),
            profile_id=(
                getattr(self.semantic_indexer.semantic_profile, "profile_id", None)
                if self.semantic_indexer is not None
                else None
            ),
            new_relative_path=new_path,
            preserve_matching_summaries=preserve_matching_summaries,
            expected_summary_profile_id=contract.get("profile_id"),
            expected_prompt_fingerprint=contract.get("prompt_fingerprint"),
        )

    def _cleanup_semantic_invalidation(self, invalidation: Dict[str, Any]) -> Dict[str, Any]:
        if self.semantic_indexer is None:
            return {
                "vectors_deleted": 0,
                "mappings_deleted": 0,
                "summaries_deleted": 0,
                "summaries_preserved": len(invalidation.get("summary_chunk_ids_preserved", [])),
                "requires_summary_regeneration": bool(
                    invalidation.get("requires_summary_regeneration", False)
                ),
            }

        profile_id = self.semantic_indexer.semantic_profile.profile_id
        if hasattr(self.semantic_indexer, "cleanup_stale_semantic_artifacts"):
            return self.semantic_indexer.cleanup_stale_semantic_artifacts(
                profile_id=profile_id,
                invalidation=invalidation,
                sqlite_store=self.store,
            )

        deleted_vectors = self.semantic_indexer.delete_stale_vectors(
            profile_id=profile_id,
            chunk_ids=list(invalidation.get("vector_chunk_ids", [])),
            sqlite_store=self.store,
        )
        deleted_summaries = self.store.delete_chunk_summaries(
            list(invalidation.get("summary_chunk_ids_to_delete", []))
        )
        return {
            "vectors_deleted": deleted_vectors,
            "mappings_deleted": len(invalidation.get("vector_chunk_ids", [])),
            "summaries_deleted": deleted_summaries,
            "summaries_preserved": len(invalidation.get("summary_chunk_ids_preserved", [])),
            "requires_summary_regeneration": bool(
                invalidation.get("requires_summary_regeneration", False)
            ),
        }

    def _cleanup_stale_vectors(self, chunk_ids: List[str]) -> None:
        """Delete stale semantic vectors for existing chunk ids.

        Raises on failure so callers using two_phase_commit can detect shadow failure.
        """
        if not self.semantic_indexer or not chunk_ids:
            return

        profile_id = self.semantic_indexer.semantic_profile.profile_id
        self.semantic_indexer.delete_stale_vectors(
            profile_id=profile_id,
            chunk_ids=chunk_ids,
            sqlite_store=self.store,
        )

    def update_from_changes(self, changes: List[FileChange]) -> IncrementalStats:
        """Update index based on file changes.

        Args:
            changes: List of file changes

        Returns:
            IncrementalStats with operation results
        """
        with lock_registry.acquire(self._get_repository_id(), repo_path=self.repo_path):
            return self._update_from_changes_locked(changes)

    def _update_from_changes_locked(self, changes: List[FileChange]) -> IncrementalStats:
        stats = IncrementalStats(start_time=datetime.now())

        # Group changes by type for efficient processing
        changes_by_type = self._group_changes_by_type(changes)

        # Process deletions first (to free up space)
        for change in changes_by_type.get("deleted", []):
            if self._remove_file(change.path):
                stats.files_removed += 1
            else:
                stats.errors += 1
                if self._pending_closeout(self._closeout_marker(change.path)):
                    stats.end_time = datetime.now()
                    return stats

        # Process renames
        for change in changes_by_type.get("renamed", []):
            if self._move_file(change.old_path, change.path):
                stats.files_moved += 1
            else:
                stats.errors += 1
                if self._pending_closeout(self._closeout_marker(change.path)):
                    stats.end_time = datetime.now()
                    return stats

        # Process additions and modifications with checkpoint-resume
        add_mod_changes = changes_by_type.get("added", []) + changes_by_type.get("modified", [])
        self._index_files_with_checkpoint(add_mod_changes, stats)

        stats.end_time = datetime.now()

        logger.info(
            f"Incremental update complete: "
            f"{stats.files_indexed} indexed, "
            f"{stats.files_removed} removed, "
            f"{stats.files_moved} moved, "
            f"{stats.files_skipped} skipped, "
            f"{stats.errors} errors "
            f"in {stats.duration_seconds():.2f}s"
        )

        return stats

    def _index_files_with_checkpoint(
        self, changes: List[FileChange], stats: IncrementalStats
    ) -> None:
        """Index add/modified files with checkpoint-resume under per-repo lock."""
        repo_id = self._get_repository_id()

        with lock_registry.acquire(repo_id, repo_path=self.repo_path):
            # Determine resume point from existing checkpoint
            ckpt = _load_ckpt(self.repo_path)
            all_paths = [c.path for c in changes]

            if ckpt is not None and ckpt.repo_id == repo_id and ckpt.remaining_paths:
                resume_from = ckpt.remaining_paths[0]
                try:
                    start_idx = all_paths.index(resume_from)
                except ValueError:
                    start_idx = 0
                pending = all_paths[start_idx:]
                existing_errors = list(ckpt.errors)
                last_completed = ckpt.last_completed_path
            else:
                pending = list(all_paths)
                existing_errors = []
                last_completed = ""

            started_at = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            errors: list = list(existing_errors)
            first_error_idx: int = -1

            for idx, path in enumerate(pending):
                result = self._index_file_outcome(path)
                if result == "indexed":
                    stats.files_indexed += 1
                    last_completed = path
                elif result == "skipped":
                    stats.files_skipped += 1
                    last_completed = path
                else:
                    stats.errors += 1
                    errors.append({"path": path, "error": "indexing failed"})
                    if first_error_idx == -1:
                        first_error_idx = idx
                        # Freeze checkpoint at first failure; remaining = from this file onward
                        _save_ckpt(
                            ReindexCheckpoint(
                                repo_id=repo_id,
                                started_at=started_at,
                                last_completed_path=last_completed,
                                remaining_paths=pending[idx:],
                                errors=errors,
                            ),
                            self.repo_path,
                        )
                    if result == "blocked":
                        break

            # Always clear on clean loop exit; errors list is for reporting, not state resumption.
            _clear_ckpt(self.repo_path)

    def _group_changes_by_type(self, changes: List[FileChange]) -> Dict[str, List[FileChange]]:
        """Group changes by their type.

        Args:
            changes: List of file changes

        Returns:
            Dictionary mapping change type to list of changes
        """
        grouped = {"added": [], "modified": [], "deleted": [], "renamed": []}

        for change in changes:
            grouped[change.change_type].append(change)

        return grouped

    def _remove_file(self, path: str) -> bool:
        """Remove a file from the index.

        Uses two_phase_commit with SQLite as primary and Qdrant as shadow.
        SQLite remove_file is irreversible (cascades across many tables), so rollback
        logs a warning rather than restoring — both ops are destructive but SQLite is
        chosen as primary because it is the authoritative record of file existence.
        """
        try:
            admitted = self._mutation_generation()
            invalidation = self._plan_semantic_invalidation(path)

            if self.dispatcher:
                full_path = self.repo_path / path
                ctx = self._dispatcher_ctx()
                marker = self._closeout_marker(path)
                if self._pending_closeout(marker):
                    if admitted is None:
                        return False
                    if not self._stored_file(self.path_resolver.normalize_path(full_path)):
                        self._drain_closeout(admitted)
                        self._clear_closeout(marker)
                        return True
                    self._invalidate_deletions(marker)

                def primary_op():
                    with _incremental_mutation(ctx, admitted):
                        result = self.dispatcher.remove_file(ctx, full_path)
                    if result is not None and result.status == IndexResultStatus.ERROR:
                        if not ctx.staging and self.store.get_pending_vector_deletions():
                            self._mark_closeout(marker)
                        raise RuntimeError("Dispatcher removal failed")
                    return result

                def shadow_op(result):
                    # Only legacy dispatchers leave cleanup to the caller.
                    if result is None:
                        self._cleanup_semantic_invalidation(invalidation)

                def rollback(captured_invalidation):
                    logger.warning(
                        f"Cannot roll back SQLite remove for {path}; "
                        "Qdrant vectors may be inconsistent."
                    )

                two_phase_commit(primary_op, shadow_op, rollback)
                self._clear_closeout(marker)
            else:
                relative_path = self.path_resolver.normalize_path(self.repo_path / path)
                repo_id = self._get_repository_id()

                def primary_op():
                    self.store.remove_file(relative_path, repo_id)
                    return invalidation

                def shadow_op(captured_invalidation):
                    self._cleanup_semantic_invalidation(captured_invalidation)

                def rollback(captured_invalidation):
                    logger.warning(
                        f"Cannot roll back SQLite remove for {path}; "
                        "Qdrant vectors may be inconsistent."
                    )

                two_phase_commit(primary_op, shadow_op, rollback)

            logger.debug(f"Removed file from index: {path}")
            return True

        except Exception as e:
            logger.error(f"Failed to remove file {path}: {e}")
            return False

    def _move_file(self, old_path: str, new_path: str) -> bool:
        """Move a file in the index (handle rename).

        Uses two_phase_commit: primary = SQLite move_file (durable, rollback via reverse
        move), shadow = Qdrant delete_stale_vectors for old_path vectors. Chunk IDs are
        captured before the primary op because SQLite no longer has the old row after move.
        """
        try:
            new_full_path = self.repo_path / new_path

            if not new_full_path.exists():
                return self._remove_file(old_path)

            admitted = self._mutation_generation()
            content_hash = self._compute_file_hash(new_full_path)
            invalidation = self._plan_semantic_invalidation(
                old_path,
                new_path=new_path,
                preserve_matching_summaries=True,
            )

            if self.dispatcher:
                old_full_path = self.repo_path / old_path
                ctx = self._dispatcher_ctx()
                marker = self._closeout_marker(new_path)
                destination = self._moved_destination(old_full_path, new_full_path, content_hash)
                if destination is not None:
                    if self._pending_closeout(marker):
                        if not admitted or self._admit_closeout() != admitted:
                            return False
                        if not ctx.staging and not self.store.repair_moved_file_path(
                            destination, new_full_path.resolve()
                        ):
                            return False
                        outcome = self._retry_closeout(
                            new_full_path, marker, admitted, content_hash
                        )
                        if outcome != "indexed":
                            return False
                    self._clear_closeout(self._closeout_marker(old_path))
                    return True
                source = self._stored_file(self.path_resolver.normalize_path(old_full_path))
                if (
                    not ctx.staging
                    and source
                    and source["content_hash"]
                    and not self._matches_indexed_content(
                        new_full_path, source["content_hash"], content_hash
                    )
                ):
                    logger.error("Rename destination differs from indexed source: %s", new_path)
                    return False
                if self._pending_closeout(marker) and not self._stored_file(
                    self.path_resolver.normalize_path(new_full_path)
                ):
                    self._invalidate_deletions(marker)

                def primary_op():
                    with _incremental_mutation(ctx, admitted):
                        result = self.dispatcher.move_file(
                            ctx, old_full_path, new_full_path, content_hash
                        )
                    if result is not None and result.status != IndexResultStatus.MOVED:
                        if result.semantic:
                            self._mark_closeout(marker)
                            if admitted and self._deletion_only(result.semantic):
                                self._mark_deletions(marker, admitted, content_hash)
                        raise RuntimeError("Dispatcher rename failed")
                    return result

                def shadow_op(result):
                    if result is None:
                        self._cleanup_semantic_invalidation(invalidation)

                def rollback(_result):
                    try:
                        self.dispatcher.move_file(ctx, new_full_path, old_full_path, content_hash)
                    except Exception as rb_exc:
                        logger.warning(f"Rollback of dispatcher move {old_path} failed: {rb_exc}")

                result = two_phase_commit(primary_op, shadow_op, rollback)
                self._clear_closeout(self._closeout_marker(old_path))
                # EnhancedDispatcher already closed out the destination. Legacy
                # dispatchers return None and still need the explicit rebuild.
                if result is None:
                    stats = self.dispatcher.rebuild_semantic_for_paths(ctx, [new_full_path])
                    if stats and (stats.get("semantic_blocked") or stats.get("semantic_failed")):
                        self._mark_closeout(marker)
                        return False
                self._clear_closeout(marker)
            else:
                old_relative = self.path_resolver.normalize_path(self.repo_path / old_path)
                new_relative = self.path_resolver.normalize_path(new_full_path)
                repo_id = self._get_repository_id()

                def primary_op():
                    self.store.move_file(old_relative, new_relative, repo_id, content_hash)
                    return invalidation

                def shadow_op(captured_invalidation):
                    self._cleanup_semantic_invalidation(captured_invalidation)

                def rollback(captured_invalidation):
                    try:
                        self.store.move_file(new_relative, old_relative, repo_id, content_hash)
                    except Exception as rb_exc:
                        logger.warning(f"Rollback of SQLite move {old_path} failed: {rb_exc}")

                two_phase_commit(primary_op, shadow_op, rollback)

            logger.debug(f"Moved file in index: {old_path} -> {new_path}")
            return True

        except Exception as e:
            logger.error(f"Failed to move file {old_path} -> {new_path}: {e}")
            return False

    def _moved_destination(
        self, old_path: Path, new_path: Path, content_hash: str
    ) -> Optional[Dict]:
        """Recognize only a recorded move to this exact indexed destination."""
        old = self.path_resolver.normalize_path(old_path)
        new = self.path_resolver.normalize_path(new_path)
        if self._stored_file(old):
            return None
        destination = self._stored_file(new)
        if not destination:
            return None
        with self.store._get_connection() as conn:
            move = conn.execute(
                "SELECT old_relative_path, content_hash FROM file_moves "
                "WHERE repository_id=? AND new_relative_path=? AND move_type='rename' "
                "ORDER BY id DESC LIMIT 1",
                (destination["repository_id"], new),
            ).fetchone()
        if (
            move is not None
            and tuple(move) == (old, content_hash)
            and self._matches_indexed_content(new_path, destination["content_hash"], content_hash)
        ):
            return destination
        return None

    def _closeout_marker(self, path: str) -> Path:
        # Keep only a retry hint outside the replaceable database and the crash
        # checkpoint. No source, prior, or generation authority survives a call.
        relative_path = self.path_resolver.normalize_path(self.repo_path / path)
        key = f"{self.ctx.repo_id if self.ctx else ''}\0{self.store.db_path}\0{relative_path}"
        digest = hashlib.sha256(key.encode()).hexdigest()
        return self.repo_path.resolve() / ".mcp-index" / f"pending-closeout-{digest}"

    @staticmethod
    def _pending_closeout(marker: Path) -> bool:
        if marker in _volatile_closeouts or _volatile_closeouts.get(marker.parent) == marker:
            return True
        try:
            return stat.S_ISDIR(marker.lstat().st_mode)
        except FileNotFoundError:
            return False

    @staticmethod
    def _mark_closeout(marker: Path) -> None:
        try:
            if marker.parent.is_symlink():
                raise OSError("Refusing redirected marker directory")
            marker.mkdir(parents=True, exist_ok=True)
            keep_out_of_git(marker.parent)
        except OSError:
            _volatile_closeouts[marker] = None
            logger.error("Could not persist pending closeout. Retry in this process.")

    @staticmethod
    def _deletion_only(stats: Dict[str, Any]) -> bool:
        # A missing semantic lease can also leave pending orphan deletions.
        return bool(stats.get("pending_vector_deletion") and stats.get("semantic_indexed", 0) > 0)

    @staticmethod
    def _deletion_phase(marker: Path, admitted: str, content_hash: str) -> Path:
        # A completed batch can only be skipped on the same bytes and generation.
        key = hashlib.sha256(f"{admitted}\0{content_hash}".encode()).hexdigest()
        return marker / f"deletions-{key}"

    def _mark_deletions(self, marker: Path, admitted: str, content_hash: str) -> None:
        # A batch that crossed a generation switch cannot attest to either side.
        try:
            if self._admit_closeout() != admitted:
                return
        except OSError, RuntimeError:
            return
        phase = self._deletion_phase(marker, admitted, content_hash)
        try:
            if marker.is_symlink() or marker.parent.is_symlink():
                raise OSError("Refusing redirected marker directory")
            phase.mkdir(exist_ok=True)
        except OSError:
            _volatile_closeouts[marker] = phase
            logger.error("Could not persist vector cleanup phase. Retry in this process.")

    @staticmethod
    def _invalidate_deletions(marker: Path) -> None:
        """Retire completed batches before shard replacement, keeping the retry hint."""
        # Never recursively delete marker contents or follow redirected parents.
        if marker.parent.is_symlink() or marker.is_symlink():
            raise OSError("Refusing redirected marker directory")
        try:
            phases = list(marker.iterdir())
        except FileNotFoundError:
            if marker not in _volatile_closeouts:
                raise
            phases = []
        if any(not re.fullmatch(r"deletions-[0-9a-f]{64}", p.name) for p in phases):
            raise OSError("Unexpected closeout marker contents")
        for phase in phases:
            phase.rmdir()
        if marker in _volatile_closeouts:
            _volatile_closeouts[marker] = None

    def _clear_closeout(self, marker: Path) -> None:
        if not self._pending_closeout(marker):
            return
        self._invalidate_deletions(marker)
        try:
            marker.rmdir()
        except FileNotFoundError:
            pass
        _volatile_closeouts.pop(marker, None)

    def _stored_file(self, relative_path: str) -> Optional[Dict]:
        # SQLite uses its own integer key, distinct from the external
        # repository identity used for locking and crash checkpoints.
        if self.ctx and self.ctx.sqlite_store is self.store:
            root = getattr(self.ctx.registry_entry, "path", None) or self.ctx.workspace_root
            repo = self.store.get_repository(str(Path(root).resolve()))
            if not repo:
                return None
            return self.store.get_file_by_path(relative_path, repo["id"])
        return self.store.get_file_by_path(relative_path, self._get_repository_id())

    def _mutation_generation(self) -> str | None:
        if not self.dispatcher or self.store.db_path == ":memory:":
            return None
        return self._admit_closeout()

    def _admit_closeout(self) -> str:
        ctx = self._dispatcher_ctx()
        if ctx.sqlite_store is not self.store or (
            self.store.registry_binding is not None
            and self.store.registry_binding != StoreRegistry.binding(ctx.registry_entry)
        ):
            raise RuntimeError("Stale incremental store")
        return generation(ctx)

    def _drain_closeout(self, admitted: str) -> None:
        ctx = self._dispatcher_ctx()
        if self._admit_closeout() != admitted:
            raise RuntimeError("Index generation changed before vector cleanup")
        if not ctx.staging and self.store.get_pending_vector_deletions():
            self.dispatcher.retry_pending_vector_deletions(ctx, admitted)
            if self._admit_closeout() != admitted:
                raise RuntimeError("Index generation changed during vector cleanup")

    def _retry_closeout(self, path: Path, marker: Path, admitted: str, content_hash: str) -> str:
        """Retry strict work without replacing the lexical shard or committed summaries."""
        ctx = self._dispatcher_ctx()
        if not self.dispatcher or generation(ctx) != admitted:
            return "blocked"
        if not self._pending_closeout(self._deletion_phase(marker, admitted, content_hash)):
            stats = self.dispatcher.rebuild_semantic_for_paths(ctx, [path])
            if (
                stats.get("semantic_blocked")
                or stats.get("semantic_failed")
                or stats.get("semantic_error")
                or generation(ctx) != admitted
            ):
                return "blocked"
            if stats.get("semantic_indexed", 0) <= 0:
                # A missing lease reports a skip too, but never reports batch units.
                if stats.get("semantic_skipped") != 1 or stats.get("total_embedding_units") != 0:
                    return "blocked"
                source = path.read_bytes()
                if (
                    hashlib.sha256(source).hexdigest() != content_hash
                    or self._decode_indexed_text(source).strip()
                ):
                    return "blocked"
            self._mark_deletions(marker, admitted, content_hash)
        self._drain_closeout(admitted)
        self._clear_closeout(marker)
        return "indexed"

    def _index_file(self, path: str) -> str:
        """Index or reindex a file.

        Args:
            path: File path relative to repository

        Returns:
            "indexed", "skipped", or "error"
        """
        outcome = self._index_file_outcome(path)
        return "error" if outcome == "blocked" else outcome

    def _index_file_outcome(self, path: str) -> str:
        """Distinguish a closeout stop from a file-local error for the batch loop."""
        retry = False
        try:
            full_path = self.repo_path / path

            if not full_path.exists():
                logger.warning(f"File not found: {path}")
                return "error"

            if not full_path.is_file():
                logger.debug(f"Skipping non-file: {path}")
                return "skipped"

            # Check if file needs reindexing
            relative_path = self.path_resolver.normalize_path(full_path)
            marker = self._closeout_marker(path)
            retry = self._pending_closeout(marker)
            admitted = self._admit_closeout() if retry else None

            stored_file = self._stored_file(relative_path)
            if admitted is not None:
                content_hash = self._compute_file_hash(full_path)
                if stored_file and self._matches_indexed_content(
                    full_path, stored_file["content_hash"], content_hash
                ):
                    return self._retry_closeout(full_path, marker, admitted, content_hash)
                if generation(self._dispatcher_ctx()) != admitted:
                    return "blocked"
            elif stored_file and not self._needs_reindex(full_path, stored_file=stored_file):
                logger.debug(f"File unchanged, skipping: {path}")
                return "skipped"

            if not self.dispatcher:
                logger.warning(f"No dispatcher available to index {path}")
                return "error"
            ctx = self._dispatcher_ctx()
            content_hash = self._compute_file_hash(full_path)
            if admitted is None:
                admitted = self._mutation_generation()
            if retry:
                # Even if these bytes later revert, the old shard's point
                # links will be gone. Fail before touching them on marker I/O.
                self._invalidate_deletions(marker)
            predecessor = None
            if stored_file is not None:
                repo_id = stored_file["repository_id"]
                if ctx.sqlite_store is self.store:
                    predecessor = capture_predecessor(ctx, full_path.resolve())
                invalidation = self._plan_semantic_invalidation(path, repository_id=repo_id)
                self._cleanup_semantic_invalidation(invalidation)
                self.store.remove_file(relative_path, repo_id)

            with _incremental_mutation(ctx, admitted):
                result = self.dispatcher.index_file(
                    ctx, full_path, **({"predecessor": predecessor} if predecessor else {})
                )
            # Legacy dispatchers return None on success.
            if result is not None and result.status != IndexResultStatus.INDEXED:
                if (
                    result.status
                    in (IndexResultStatus.SKIPPED_UNCHANGED, IndexResultStatus.SKIPPED_TOCTOU)
                    or is_unsupported_file_result(result)
                    or result.error == "Path excluded by repository policy"
                ):
                    return "blocked" if retry else "skipped"
                if result.semantic or result.error == "Semantic indexing did not complete":
                    self._mark_closeout(marker)
                    if admitted and result.semantic and self._deletion_only(result.semantic):
                        current = self._stored_file(relative_path)
                        if current and self._matches_indexed_content(
                            full_path, current["content_hash"], content_hash
                        ):
                            self._mark_deletions(marker, admitted, content_hash)
                    return "blocked"
                return "error"
            if retry:
                self._clear_closeout(marker)

            logger.debug(f"Indexed file: {path}")
            return "indexed"

        except Exception as e:
            logger.error(f"Failed to index file {path}: {e}")
            return "blocked" if retry else "error"

    def _needs_reindex(self, file_path: Path, stored_file: Optional[Dict] = None) -> bool:
        """Check if a file needs to be reindexed.

        Args:
            file_path: Absolute file path
            stored_file: Optional cached file record

        Returns:
            True if file needs reindexing
        """
        try:
            # Compute current file hash
            current_hash = self._compute_file_hash(file_path)

            # Get stored hash from database
            relative_path = self.path_resolver.normalize_path(file_path)
            stored_file = stored_file or self._stored_file(relative_path)
            if not stored_file:
                # File not in index
                return True

            stored_hash = stored_file.get("content_hash") or stored_file.get("hash")
            if not stored_hash:
                # No hash stored, reindex
                return True

            # Compare hashes
            if current_hash != stored_hash and (
                not self.dispatcher
                or not self._matches_indexed_content(file_path, stored_hash, current_hash)
            ):
                return True

            if self.semantic_indexer is None:
                return False

            invalidation = self._plan_semantic_invalidation(
                relative_path,
                new_path=relative_path,
                preserve_matching_summaries=True,
                repository_id=stored_file["repository_id"],
            )
            preserved = len(invalidation.get("summary_chunk_ids_preserved", []))
            source_chunks = len(invalidation.get("source_chunk_ids", []))
            return bool(
                invalidation.get("summary_chunk_ids_to_delete")
                or invalidation.get("requires_summary_regeneration", False)
                or preserved != source_chunks
            )

        except Exception as e:
            logger.error(f"Error checking if file needs reindex: {e}")
            # On error, assume it needs reindexing
            return True

    @staticmethod
    def _decode_indexed_text(source: bytes) -> str:
        try:
            return source.decode("utf-8")
        except UnicodeDecodeError:
            return source.decode("latin-1")

    def _matches_indexed_content(self, path: Path, stored_hash: str | None, raw_hash: str) -> bool:
        if stored_hash == raw_hash:
            return True
        if not stored_hash:
            return False
        # Dispatcher shards hash universal-newline text. Move records hash raw bytes.
        source = path.read_bytes()
        if hashlib.sha256(source).hexdigest() != raw_hash:
            return False
        text = self._decode_indexed_text(source).replace("\r\n", "\n").replace("\r", "\n")
        return hashlib.sha256(text.encode("utf-8")).hexdigest() == stored_hash

    def _compute_file_hash(self, file_path: Path) -> str:
        """Compute SHA-256 hash of file content.

        Args:
            file_path: File path

        Returns:
            Hex digest of file hash
        """
        sha256_hash = hashlib.sha256()

        try:
            with open(file_path, "rb") as f:
                # Read in chunks to handle large files
                for byte_block in iter(lambda: f.read(4096), b""):
                    sha256_hash.update(byte_block)

            return sha256_hash.hexdigest()

        except Exception as e:
            logger.error(f"Failed to compute hash for {file_path}: {e}")
            # Return a unique value that will force reindexing
            return f"error_{datetime.now().timestamp()}"

    def _get_repository_id(self) -> str:
        """Get repository ID for current repository.

        Returns:
            Repository ID
        """
        # This is a simplified version - in practice would use the registry
        try:
            import subprocess

            result = subprocess.run(
                ["git", "config", "--get", "remote.origin.url"],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                check=True,
                env=get_full_env(),
            )
            remote_url = result.stdout.strip()
            return hashlib.sha256(remote_url.encode()).hexdigest()[:12]
        except Exception:
            # Fallback to path-based ID
            return hashlib.sha256(str(self.repo_path).encode()).hexdigest()[:12]

    def validate_index_integrity(self) -> Dict[str, int]:
        """Validate that index matches current file system state.

        Returns:
            Dictionary with validation statistics
        """
        stats = {
            "total_indexed": 0,
            "files_missing": 0,
            "files_changed": 0,
            "files_ok": 0,
        }

        repo_id = self._get_repository_id()

        # Get all indexed files
        indexed_files = self.store.get_all_files(repo_id)
        stats["total_indexed"] = len(indexed_files)

        for file_info in indexed_files:
            relative_path = file_info.get("path")
            if not relative_path:
                continue

            full_path = self.repo_path / relative_path

            if not full_path.exists():
                stats["files_missing"] += 1
            elif self._needs_reindex(full_path, stored_file=file_info):
                stats["files_changed"] += 1
            else:
                stats["files_ok"] += 1

        return stats
