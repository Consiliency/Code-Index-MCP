"""Resolves filesystem paths to RepoContext via the RepositoryRegistry."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, ContextManager, Iterator, Optional, TypeVar

from mcp_server.config.index_config import INDEXING_DISABLED
from mcp_server.core.repo_context import RepoContext
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadiness,
    RepositoryReadinessState,
    fresh_readiness,
)
from mcp_server.indexing.lock_registry import (
    WriteGate,
    failed_build_kept_index,
    live_rebuild_owner,
    lock_registry,
)
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.store_registry import IndexChangedWhileOpening, StoreRegistry

if TYPE_CHECKING:
    from mcp_server.storage.git_index_manager import GitAwareIndexManager, IndexSyncResult

logger = logging.getLogger(__name__)
_MutationResult = TypeVar("_MutationResult")


class RepositoryMutationCancelled(RuntimeError):
    """A cancelled staged mutation that was not published."""

    def __init__(self, outcome: dict, *, sync: IndexSyncResult):
        super().__init__("Staged mutation cancelled without publication")
        self.outcome = outcome
        self.sync = sync


INDEX_KEPT_IN_SERVICE = "The previous index was not changed and stays in service."
INDEX_KEPT_NOT_CURRENT = (
    "The previous index was not changed, but it does not match the current checkout."
)


NO_INDEX_IN_SERVICE = "No index is in service until a full rebuild succeeds."


def kept_index_note(sync: Any) -> Optional[str]:
    """What to say of the previous index after a failed update; None if it needs a rebuild."""
    if getattr(sync, "previous_generation_serving", False) is not True:
        return None
    readiness = getattr(sync, "readiness", None) or {}
    if readiness.get("ready") is True:
        return INDEX_KEPT_IN_SERVICE
    outdated = (
        RepositoryReadinessState.STALE_COMMIT.value,
        RepositoryReadinessState.WRONG_BRANCH.value,
    )
    return INDEX_KEPT_NOT_CURRENT if readiness.get("state") in outdated else None


class RepositoryMutationNeedsRebuild(RuntimeError):
    """A failed scoped mutation was not published, and its failure is on record.

    ``kept_index_note(sync)`` says whether the previous index stays in service.
    Without one, only a rebuild of the whole repository helps.
    """

    def __init__(self, sync: IndexSyncResult):
        super().__init__(
            "Scoped index update failed. "
            f"{kept_index_note(sync) or 'The index requires a full rebuild.'}"
        )
        self.sync = sync


class RepositoryMutationOwnerChanged(RuntimeError):
    """A scoped mutation was not published and recorded no failure.

    It lost its registry owner, or it was dropped and the previous generation
    still serves (``sync.previous_generation_serving``). Callers report ``sync``.
    """

    def __init__(self, sync: IndexSyncResult):
        super().__init__("The repository registration or generation changed during reindex.")
        self.sync = sync


class RepositoryMutationDisabled(RuntimeError):
    """The repository's ``.mcp-index.json`` turns indexing off; nothing was written."""

    def __init__(self, sync: IndexSyncResult):
        super().__init__(sync.error or "Indexing is disabled for this repository")
        self.sync = sync


def _only_semantic_work_failed(result: Any) -> bool:
    """Whether a failed or cancelled mutation still stored all of its text rows."""
    if isinstance(result, dict):
        if result.get("semantic_only_failure") is True:
            return True
        return (
            result.get("lexical_stage") == "completed"
            and not result.get("storage_failure_family")
            and not any(result.get(key) for key in ("failed_files", "error", "low_level_blocker"))
        )
    semantic = getattr(result, "semantic", None)
    return (
        isinstance(semantic, dict)
        and bool(semantic.get("semantic_failed") or semantic.get("semantic_blocked"))
        and not semantic.get("storage_failure_family")
    )


@dataclass(frozen=True)
class WriteTarget:
    """A published generation chosen for a write, captured before its store is opened.

    ``binding`` holds the file identity seen at capture. ``StoreRegistry.binding``
    stats the file when called, so comparing two registry entries later cannot
    notice that the file was replaced at the same path in between.
    """

    repo_id: str
    registry_entry: Any
    binding: tuple


class RepositoryWriteRefused(RuntimeError):
    """A write to a published generation was not admitted, or lost its target."""

    def __init__(self, gate: WriteGate, *, committed: bool = False):
        super().__init__(f"Repository write refused: {gate.value}")
        self.gate = gate
        self.committed = committed


def run_repository_mutation(resolver, ctx, operation: Callable):
    """Share writer admission across synchronous and task-backed entrypoints."""
    if ctx is None:
        return operation(ctx)
    if isinstance(resolver, RepoResolver):
        from mcp_server.storage.git_index_manager import GitAwareIndexManager

        # Before the lock, for the reasons in _disabled_refusal; mutate checks again.
        refusal = GitAwareIndexManager._disabled_refusal(ctx.registry_entry)
        if refusal is not None:
            raise RepositoryMutationDisabled(refusal)
    with lock_registry.acquire(ctx.repo_id, repo_path=ctx.workspace_root):
        if isinstance(resolver, RepoResolver):
            return resolver.mutate(ctx, operation)
        return operation(ctx)


def _find_git_root(start: Path) -> Optional[Path]:
    """Walk up from `start` to find the nearest directory containing `.git`
    (file for worktrees, dir for main clones). Returns None if none found."""
    current = start.expanduser().resolve()
    if current.is_file():
        current = current.parent
    while True:
        if (current / ".git").exists():
            return current
        if current.parent == current:
            return None
        current = current.parent


class RepoResolver:
    """Resolves arbitrary selectors to a RepoContext, or None when
    the selector is outside any registered repository. Does NOT auto-register."""

    def __init__(self, registry: RepositoryRegistry, store_registry: StoreRegistry):
        self._registry = registry
        self._store_registry = store_registry
        self._index_manager: Optional[GitAwareIndexManager] = None

    def classify(self, selector: str | Path) -> RepositoryReadiness:
        """Classify repository readiness for a selector without registering it."""
        return ReadinessClassifier.classify_path(self._registry, selector)

    def resolve(self, selector: str | Path) -> Optional[RepoContext]:
        readiness = self.classify(selector)
        if readiness.state in {
            RepositoryReadinessState.UNREGISTERED_REPOSITORY,
            RepositoryReadinessState.UNSUPPORTED_WORKTREE,
            RepositoryReadinessState.AMBIGUOUS_SELECTOR,
        }:
            return None

        return self._context_from_readiness(readiness)

    def resolve_ready(self, selector: str | Path) -> Optional[RepoContext]:
        """Resolve only when this operation's own classification is queryable.

        That is ``ready``, or ``stale_commit`` while a live rebuild indexes a
        newer commit and the published generation keeps serving (#145).
        Mutations still hold the writer lock, so no live rebuild can run then.
        """
        readiness = self.classify(selector)
        if not readiness.queryable:
            return None
        try:
            ctx = self._context_from_readiness(readiness)
        except IndexChangedWhileOpening:
            return None
        return ctx if ctx is not None and self.is_current(ctx) else None

    def is_current(self, ctx: RepoContext) -> bool:
        """Return whether the bound generation is queryable, including served stale."""
        return self._current_readiness(ctx) is not None

    def fresh_query_readiness(
        self, ctx: RepoContext, admitted: Optional[RepositoryReadiness] = None
    ) -> Optional[RepositoryReadiness]:
        """Recheck the borrowed generation outside the admission snapshot.

        A live rebuild can leave the binding intact while changing the answer
        from ready to served stale. Return that observation for hits and misses,
        preserving the selector's diagnostic path (absent for names and IDs).
        """
        with fresh_readiness():
            current = self._current_readiness(ctx)
        if current is not None and admitted is not None and admitted.requested_path:
            return replace(current, requested_path=admitted.requested_path)
        return current

    def _current_readiness(self, ctx: RepoContext) -> Optional[RepositoryReadiness]:
        try:
            info = self._registry.get(ctx.repo_id)
            if (
                info is None
                or info.last_indexed_commit != ctx.registry_entry.last_indexed_commit
                or info.last_indexed_branch != ctx.registry_entry.last_indexed_branch
                or self._store_registry.binding(info)
                != self._store_registry.binding(ctx.registry_entry)
            ):
                return None
            _info, readiness = ReadinessClassifier.classify_current(self._registry, info)
            # Check the store last so a swap during the Git observation also refuses the read.
            if readiness.queryable and self._store_registry.is_current(
                ctx.repo_id, ctx.sqlite_store
            ):
                return readiness
            return None
        except Exception:
            return None

    def accepts_writes(self, ctx: Optional[RepoContext]) -> bool:
        """True while ``ctx`` may persist into its published generation (#145).

        A staged build fences the registry entry before it snapshots the live
        file, so any write after that could vanish when it publishes. Reads keep
        being served during a live rebuild, but persistent writers (summaries)
        check this before they start and between batches. Registry and file
        identity only; no git.
        """
        if ctx is None:
            return False
        return self._accepts_writes_for(ctx.repo_id, ctx.registry_entry)

    def _accepts_writes_for(self, repo_id: str, expected: Any) -> bool:
        try:
            info = self._registry.get(repo_id)
            return (
                info is not None
                and (not info.staleness_reason or failed_build_kept_index(info))
                and self._store_registry.binding(info) == self._store_registry.binding(expected)
            )
        except Exception as exc:
            logger.warning(
                "Could not check the registration of %s: %s", repo_id, type(exc).__name__
            )
            return False

    def write_fence(self, ctx: RepoContext) -> Callable[[], ContextManager[bool]]:
        """Return a write fence bound to ctx's registration and published generation."""
        return self.generation_write_fence(ctx.repo_id, ctx.registry_entry, ctx.workspace_root)

    def generation_write_fence(
        self, repo_id: str, expected: Any, repo_path: Path
    ) -> Callable[[], ContextManager[bool]]:
        """Return a fence that persistent writers enter around each write (#145).

        Entering it takes the repository writer lock without waiting, so no
        staged build can begin until the write commits. It yields a
        ``WriteGate`` (falsy unless ``ALLOWED``):

        - ``FENCED`` when a staged rebuild owns the generation (a live owner
          holds the lock, or the registry entry is fenced) or the
          registration or generation changed: the work is obsolete.
        - ``BUSY`` when another writer holds the lock but the generation is
          unchanged and no rebuild runs: the write is retryable.
        """

        @contextmanager
        def fence() -> Iterator[WriteGate]:
            held = lock_registry.acquire(repo_id, repo_path=repo_path, timeout=0)
            try:
                held.__enter__()
            except TimeoutError:
                yield self._contended_gate(repo_id, expected, repo_path)
                return
            try:
                yield (
                    WriteGate.ALLOWED
                    if self._accepts_writes_for(repo_id, expected)
                    else WriteGate.FENCED
                )
            finally:
                held.__exit__(None, None, None)

        return fence

    def _contended_gate(self, repo_id: str, expected: Any, repo_path: Path) -> WriteGate:
        """Classify a held writer lock: a rebuild (or changed generation) vs. a busy writer."""
        if not self._accepts_writes_for(repo_id, expected):
            return WriteGate.FENCED
        if (
            live_rebuild_owner(
                Path(repo_path),
                registration_id=getattr(expected, "registration_id", None),
                published_generation=getattr(expected, "index_generation", None),
            )
            is not None
        ):
            # The build holds the lock and recorded itself before fencing.
            return WriteGate.FENCED
        return WriteGate.BUSY

    def has_registrations(self) -> bool:
        """Return whether any repository is registered."""
        return bool(self._registry.list_all())

    def capture_write_target(self, repo_id: str) -> Optional[WriteTarget]:
        """Capture the published generation of ``repo_id`` without opening its store."""
        info = self._registry.get(repo_id)
        if info is None:
            return None
        return WriteTarget(repo_id, info, self._store_registry.binding(info))

    def _still_targets(self, target: WriteTarget) -> bool:
        """Return whether ``target`` is still the published generation, file included."""
        info = self._registry.get(target.repo_id)
        return (
            info is not None
            and (not info.staleness_reason or failed_build_kept_index(info))
            and self._store_registry.binding(info) == target.binding
        )

    def generation_changed(self, target: WriteTarget) -> bool:
        """Return whether ``target`` was superseded. Raises if the registry is unreadable."""
        return not self._still_targets(target)

    @contextmanager
    def published_write(self, target: WriteTarget) -> Iterator[RepoContext]:
        """Change ``target`` in place, in one transaction under its writer lock (#165).

        The lock is taken without waiting and before the store is opened, since
        opening can issue DDL, and is held through the commit. A staged rebuild
        therefore snapshots either before admission, which this refuses, or
        after the commit. The registration, generation and file are checked on
        admission, before the commit (rolling back) and after it.

        Raises ``RepositoryWriteRefused``. Must be entered and left on one thread.
        """
        entry = target.registry_entry
        fence = self.generation_write_fence(target.repo_id, entry, Path(entry.path))
        with fence() as gate:
            if not gate:
                raise RepositoryWriteRefused(WriteGate.of(gate))
            ctx = None
            if self._still_targets(target):
                try:
                    with fresh_readiness():
                        ctx = self.resolve_ready(target.repo_id)
                except KeyError, RuntimeError:
                    # The generation or its file changed while the store was opened.
                    logger.warning("Write target %s changed before admission", target.repo_id)
            if ctx is None or ctx.sqlite_store.registry_binding != target.binding:
                raise RepositoryWriteRefused(WriteGate.FENCED)
            ctx.sqlite_store._require_writable()
            with ctx.sqlite_store._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                yield ctx
                if not self._still_targets(target):
                    raise RepositoryWriteRefused(WriteGate.FENCED)
            try:
                current = self._still_targets(target)
            except Exception as exc:
                # The change is committed, so a plain error would hide it.
                logger.warning(
                    "Could not recheck %s after its commit: %s", target.repo_id, type(exc).__name__
                )
                current = False
            if not current:
                raise RepositoryWriteRefused(WriteGate.FENCED, committed=True)

    def mutate(
        self,
        ctx: RepoContext,
        operation: Callable[[RepoContext], _MutationResult],
        *,
        writes_vectors: bool = True,
    ) -> _MutationResult:
        """Run a scoped mutation in the same staged boundary as full rebuilds.

        ``writes_vectors=False`` promises that ``operation`` does no semantic
        work, so an index without vectors is updated without the vector store.
        """
        with lock_registry.acquire(ctx.repo_id, repo_path=ctx.workspace_root):
            if not self.is_current(ctx):
                raise RuntimeError("Repository generation changed before mutation")
            current = self.resolve_ready(ctx.workspace_root)
            if (
                current is None
                or current.generation_key != ctx.generation_key
                # Mutations need a ready index, not one served stale (#145).
                or not self.classify(ctx.workspace_root).ready
            ):
                raise RuntimeError("Repository became unavailable before mutation")
            if self._index_manager is None:
                raise RuntimeError("Staged repository mutation owner is unavailable")
            from mcp_server.dispatcher.dispatcher_enhanced import FileMutationFailed
            from mcp_server.storage.git_index_manager import UpdateResult

            outcome: list[_MutationResult] = []

            def staged_operation(stage):
                try:
                    result = operation(stage)
                except FileMutationFailed as exc:
                    return UpdateResult(failed=1, errors=[f"Failed to index {exc}"])
                outcome.append(result)
                if isinstance(result, dict):
                    failed = any(
                        result.get(key)
                        for key in (
                            "failed_files",
                            "semantic_failed",
                            "semantic_blocked",
                            "cancelled",
                            "error",
                            "semantic_error",
                            "low_level_blocker",
                        )
                    )
                    indexed = result.get("indexed_files", 0)
                    errors = result.get("errors")
                    cancelled = bool(result.get("cancelled"))
                else:
                    status = getattr(result, "status", None)
                    failed = status not in {"indexed", "deleted", "moved", "skipped_unchanged"}
                    indexed = int(status == "indexed")
                    error = getattr(result, "error", None)
                    errors = [f"{getattr(result, 'path', 'file')}: {error}"] if error else None
                    cancelled = False
                    semantic = getattr(result, "semantic", None) or {}
                    failed = failed or bool(
                        semantic.get("semantic_failed") or semantic.get("semantic_blocked")
                    )
                failures = int(bool(failed))
                semantic_only = _only_semantic_work_failed(result)
                return UpdateResult(
                    indexed=indexed,
                    failed=failures,
                    # The failure's record shows them redacted, as after a sync.
                    errors=list(errors or ()) if failed and not semantic_only else None,
                    semantic_only_failures=failures if semantic_only else 0,
                    cancelled=cancelled,
                )

            sync = self._index_manager._rebuild_repository_index_locked(
                ctx.repo_id,
                stage_operation=staged_operation,
                expected_owner=ctx.registry_entry,
                **({} if writes_vectors else {"writes_vectors": False}),
            )
            if sync.action != "full_index":
                if sync.code == INDEXING_DISABLED:
                    raise RepositoryMutationDisabled(sync)
                if outcome and isinstance(outcome[0], dict) and outcome[0].get("cancelled"):
                    raise RepositoryMutationCancelled(outcome[0], sync=sync)
                if sync.failure_recorded:
                    raise RepositoryMutationNeedsRebuild(sync)
                if (
                    getattr(sync, "previous_generation_serving", False) is True
                    or sync.failed_database_retained
                    or sync.failed_history_recorded
                ):
                    raise RepositoryMutationOwnerChanged(sync)
                raise RuntimeError("Staged mutation did not publish; rebuild required")
            if isinstance(outcome[0], dict):
                outcome[0]["mutation_performed"] = True
            return outcome[0]

    def _context_from_readiness(self, readiness: RepositoryReadiness) -> Optional[RepoContext]:
        repo_id = readiness.repository_id
        if repo_id is None:
            return None

        info = self._registry.get(repo_id)
        if info is None:
            return None

        tracked_branch = info.tracked_branch or ""

        store = self._store_registry.get(repo_id)
        if store.registry_binding != self._store_registry.binding(info):
            return None
        if readiness.requested_path:
            requested_path = Path(readiness.requested_path)
        else:
            requested_path = Path(info.path).expanduser().resolve()

        workspace_root = Path(info.path).expanduser().resolve()
        return RepoContext(
            repo_id=repo_id,
            sqlite_store=store,
            workspace_root=workspace_root,
            tracked_branch=tracked_branch,
            registry_entry=info,
            requested_path=requested_path,
        )
