"""Task-backed reindex execution helpers."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import anyio
import mcp.types as types

from mcp_server.cli.task_runtime import SafeTaskProtocolError, TaskContext
from mcp_server.core.repo_resolver import (
    INDEX_KEPT_IN_SERVICE,
    RepositoryMutationCancelled,
    RepositoryMutationDisabled,
    RepositoryMutationNeedsRebuild,
    RepositoryMutationOwnerChanged,
    kept_index_note,
    run_repository_mutation,
)
from mcp_server.dispatcher.dispatcher_enhanced import (
    FileMutationFailed,
    IndexResult,
    IndexResultStatus,
    SemanticMutationIncomplete,
)
from mcp_server.indexing.checkpoint import ReindexCheckpoint
from mcp_server.indexing.checkpoint import clear as clear_checkpoint
from mcp_server.indexing.checkpoint import save
from mcp_server.indexing.lock_registry import lock_registry
from mcp_server.storage.mcp_task_registry import MCPTaskRegistry

if TYPE_CHECKING:
    from mcp_server.storage.git_index_manager import IndexSyncResult

REINDEX_CANCELLED_UNPUBLISHED = "Reindex cancelled without publishing a generation."
REINDEX_CANCELLED_PUBLISHED = (
    "Cancellation observed after a mutation; published changes were not rolled back."
)
REINDEX_RECOVERY_HINT = (
    "If `mcp-index repository status` shows an error, fix its cause first. Then call `reindex` "
    "with `repository` and without `path`, or run `mcp-index repository sync` in the repository."
)
REINDEX_OWNER_CHANGED_HINT = "Check the current repository status before retrying."
REINDEX_CANCELLED_NEEDS_REBUILD = (
    "Reindex cancelled without publishing a generation; a full rebuild is required."
)
REINDEX_CANCELLED_INDEX_KEPT = f"{REINDEX_CANCELLED_UNPUBLISHED} {INDEX_KEPT_IN_SERVICE}"


def reindex_failure_effect() -> dict[str, Any]:
    """Public effect of an owner-checked, durably failed staged update."""
    return {
        "cause": "partial_index_failure",
        "hint": REINDEX_RECOVERY_HINT,
        "mutation_performed": True,
        "generation_published": False,
    }


def staged_reindex_failure_effect(sync: IndexSyncResult) -> dict[str, Any]:
    """Project the durable effects observed for the writer's own failed generation."""
    if sync.failure_recorded:
        return reindex_failure_effect()
    if getattr(sync, "previous_generation_serving", False) is True:
        return {"mutation_performed": False}
    if sync.failed_database_retained or sync.failed_history_recorded:
        return {
            "cause": "repository_owner_changed",
            "hint": REINDEX_OWNER_CHANGED_HINT,
            "mutation_performed": True,
            "generation_published": False,
            "registry_failure_recorded": False,
            "failed_database_retained": sync.failed_database_retained,
            "failed_history_recorded": sync.failed_history_recorded,
        }
    return {"mutation_performed": False}


def _call_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, indent=2))],
        structured_content=payload,
        is_error=is_error,
    )


def _file_mutation_count(mutation: Any) -> int:
    """Accept completed file mutations, including truthful no-op results."""
    if not isinstance(mutation, IndexResult):
        raise RuntimeError("File indexing did not return a completion result")
    semantic = mutation.semantic or {}
    if semantic.get("semantic_failed") or semantic.get("semantic_blocked"):
        raise SemanticMutationIncomplete("Required semantic mutation did not complete")
    if mutation.status == IndexResultStatus.SKIPPED_UNCHANGED:
        return 0
    if mutation.status != IndexResultStatus.INDEXED:
        raise FileMutationFailed(f"{mutation.path}: {mutation.error or mutation.status.value}")
    return 1


def _record_reindexed_files(active_store: Any, workspace_root: Path, target_path: Path) -> int:
    """Count dispatcher-persisted rows without importing working-tree files."""
    if active_store is None:
        return 0
    try:
        target_path.resolve().relative_to(workspace_root.resolve())
    except ValueError:
        return 0
    relative = active_store.path_resolver.normalize_path(target_path)
    with active_store._get_connection() as connection:
        if relative == ".":
            return cast(
                int,
                connection.execute(
                    "SELECT COUNT(*) FROM files WHERE COALESCE(is_deleted, 0) = 0"
                ).fetchone()[0],
            )
        prefix = relative.rstrip("/") + "/"
        return cast(
            int,
            connection.execute(
                "SELECT COUNT(*) FROM files WHERE COALESCE(is_deleted, 0) = 0 "
                "AND (relative_path = ? OR substr(relative_path, 1, ?) = ?)",
                (relative, len(prefix), prefix),
            ).fetchone()[0],
        )


def _candidate_checkpoint_paths(target_path: Path, workspace_root: Path) -> list[str]:
    workspace_root = workspace_root.expanduser().resolve(strict=True)
    if target_path.is_file():
        try:
            return [
                target_path.expanduser().resolve(strict=True).relative_to(workspace_root).as_posix()
            ]
        except OSError, ValueError:
            return []
    candidates: list[str] = []
    for path in target_path.rglob("*"):
        if not path.is_file() or ".git" in path.parts or ".mcp-index" in path.parts:
            continue
        try:
            candidates.append(
                path.expanduser().resolve(strict=True).relative_to(workspace_root).as_posix()
            )
        except OSError, ValueError:
            continue
    return candidates


def _save_checkpoint(
    *,
    ctx: Any,
    pending_paths: list[str],
    last_completed_path: str,
) -> None:
    save(
        ReindexCheckpoint(
            repo_id=ctx.repo_id,
            started_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            last_completed_path=last_completed_path,
            remaining_paths=pending_paths,
        ),
        ctx.workspace_root,
    )


async def run_reindex_task(
    *,
    task: TaskContext,
    registry: MCPTaskRegistry,
    dispatcher: Any,
    ctx: Any,
    active_store: Any,
    target_path: Path,
    requested_path: str | None,
    repo_resolver: Any = None,
) -> types.CallToolResult:
    repository_scope = str(ctx.workspace_root) if ctx is not None else str(target_path)
    await registry.bind_task(
        task.task_id,
        tool_name="reindex",
        repository=repository_scope,
    )

    if ctx is None:
        raise RuntimeError("Task-backed reindex requires a repository context")

    workspace_root = ctx.workspace_root.expanduser().resolve(strict=True)
    target_path = target_path.expanduser().resolve(strict=True)
    try:
        target_path.relative_to(workspace_root)
    except ValueError:
        payload = {
            "error": "Reindex path is outside the selected repository",
            "code": "path_outside_selected_repository",
            "repository_id": ctx.repo_id,
            "path": str(target_path),
            "mutation_performed": False,
        }
        return _call_tool_result(payload, is_error=True)

    file_scope = bool(requested_path and target_path.is_file())
    pending_paths = _candidate_checkpoint_paths(target_path, ctx.workspace_root)
    last_completed_path = ""

    loop = asyncio.get_running_loop()

    async def cancel_observer() -> None:
        while not task.is_cancelled:
            if await registry.is_cancellation_requested(task.task_id):
                task.request_cancellation()
                return
            await anyio.sleep(0.1)

    def publish_progress(progress: dict[str, Any], source_root: Path) -> None:
        nonlocal last_completed_path

        progress_path = progress.get("last_progress_path")
        if progress_path:
            progress_file = Path(progress_path)
            if progress_file.is_relative_to(source_root):
                relative = progress_file.relative_to(source_root)
                last_completed_path = relative.as_posix()
                progress_path = str(workspace_root / relative)
                progress = {**progress, "last_progress_path": progress_path}
                if last_completed_path in pending_paths:
                    pending_paths.remove(last_completed_path)
                _save_checkpoint(
                    ctx=ctx,
                    pending_paths=pending_paths,
                    last_completed_path=last_completed_path,
                )

        status_message = f"Reindex {progress.get('stage', 'working')}" + (
            f": {progress_path}" if progress_path else ""
        )
        asyncio.run_coroutine_threadsafe(
            registry.record_progress(
                task.task_id,
                status_message=status_message,
                progress=progress,
            ),
            loop,
        )

    def do_work(current) -> dict[str, Any]:
        if task.is_cancelled:
            return {"cancelled": True, "indexed_files": 0, "mutation_performed": False}
        if file_scope:
            mutation = dispatcher.index_file(current, target_path)
            indexed_files = _file_mutation_count(mutation)
            durable_files = _record_reindexed_files(
                current.sqlite_store, ctx.workspace_root, target_path
            )
            return {
                "path": str(target_path),
                "mode": "file",
                "indexed_files": indexed_files,
                "durable_files": durable_files,
                "mutation_performed": bool(indexed_files),
                "cancelled": task.is_cancelled,
                "message": (
                    f"Reindexed file: {requested_path}" if indexed_files else "File unchanged"
                ),
                "error": getattr(mutation, "error", None),
            }

        outcome = dispatcher.index_directory(
            current,
            target_path,
            recursive=True,
            progress_callback=lambda progress: publish_progress(progress, current.workspace_root),
            cancel_check=lambda: task.is_cancelled,
        )
        if not outcome.get("cancelled") and not task.is_cancelled:
            outcome["durable_files"] = _record_reindexed_files(
                current.sqlite_store, ctx.workspace_root, target_path
            )
            outcome["lexical_rows"] = current.sqlite_store.rebuild_fts_code()
        outcome["cancelled"] = bool(outcome.get("cancelled") or task.is_cancelled)
        outcome["mutation_performed"] = not getattr(current, "staging", False)
        return outcome

    mutation_returned = False
    index_kept = False

    def mutate_with_checkpoint() -> tuple[dict[str, Any], dict[str, Any]] | types.CallToolResult:
        nonlocal index_kept, mutation_returned
        with lock_registry.acquire(ctx.repo_id, repo_path=ctx.workspace_root):
            effect: dict[str, Any] = {}

            def start(current) -> dict[str, Any]:
                if not task.is_cancelled:
                    _save_checkpoint(
                        ctx=ctx,
                        pending_paths=pending_paths,
                        last_completed_path=last_completed_path,
                    )
                return do_work(current)

            try:
                outcome = run_repository_mutation(repo_resolver, ctx, start)
            except RepositoryMutationCancelled as exc:
                outcome = exc.outcome
                effect = staged_reindex_failure_effect(exc.sync)
                index_kept = kept_index_note(exc.sync) == INDEX_KEPT_IN_SERVICE
            except (
                RepositoryMutationDisabled,
                RepositoryMutationNeedsRebuild,
                RepositoryMutationOwnerChanged,
            ) as exc:
                # The ordinary dispatcher owns the public refusal envelopes.
                from mcp_server.cli.stdio_runner import _to_call_tool_result
                from mcp_server.cli.tool_handlers import (
                    _scoped_reindex_failure,
                    _staged_rebuild_failure,
                )

                refusal = (
                    _scoped_reindex_failure(exc.sync)
                    if isinstance(exc, RepositoryMutationNeedsRebuild)
                    else _staged_rebuild_failure(exc.sync)
                )
                return _to_call_tool_result(refusal)
            else:
                mutation_returned = True
                if not outcome.get("cancelled") or outcome.get("mutation_performed"):
                    clear_checkpoint(ctx.workspace_root)
            return outcome, effect

    def mutate() -> (
        tuple[dict[str, Any], dict[str, Any]] | types.CallToolResult | SafeTaskProtocolError
    ):
        try:
            return mutate_with_checkpoint()
        except SafeTaskProtocolError as exc:
            return exc
        except Exception:
            # Only exceptions inside the ordinary mutation boundary get tool
            # results. Runtime and settlement faults retain their own handling.
            from mcp_server.cli.stdio_runner import _to_call_tool_result
            from mcp_server.cli.tool_handlers import (
                _file_reindex_failure,
                _tool_execution_failure,
            )

            response = (
                _file_reindex_failure(target_path, requested_path)
                if file_scope and not mutation_returned
                else _tool_execution_failure("reindex")
            )
            return _to_call_tool_result(response)

    async with anyio.create_task_group() as tg:
        tg.start_soon(cancel_observer)
        with anyio.CancelScope(shield=True):
            result = await anyio.to_thread.run_sync(mutate, abandon_on_cancel=False)
        tg.cancel_scope.cancel()
    if isinstance(result, SafeTaskProtocolError):
        raise result
    if isinstance(result, types.CallToolResult):
        return result
    outcome, staged_effect = result

    if outcome.get("cancelled") or task.is_cancelled:
        mutation_performed = bool(
            staged_effect.get("mutation_performed", outcome.get("mutation_performed"))
        )
        failed_stage = staged_effect.get("generation_published") is False
        status_message = REINDEX_CANCELLED_UNPUBLISHED
        if mutation_performed and not failed_stage:
            status_message = REINDEX_CANCELLED_PUBLISHED
        merge_note = status_message
        if staged_effect.get("cause") == "partial_index_failure":
            merge_note = (
                REINDEX_CANCELLED_INDEX_KEPT if index_kept else REINDEX_CANCELLED_NEEDS_REBUILD
            )
        payload = {
            **staged_effect,
            "path": str(target_path),
            "mode": "file" if file_scope else "merge",
            "mutation_performed": mutation_performed,
            **({"error": outcome.get("error")} if outcome.get("mode") == "file" else {}),
            "indexed_files": outcome.get("indexed_files"),
            "ignored_files": outcome.get("ignored_files"),
            "failed_files": outcome.get("failed_files"),
            "total_files": outcome.get("total_files"),
            "by_language": outcome.get("by_language"),
            "lexical_rows": None,
            "durable_files": None,
            "semantic_indexed": outcome.get("semantic_indexed"),
            "semantic_failed": outcome.get("semantic_failed"),
            "semantic_skipped": outcome.get("semantic_skipped"),
            "semantic_blocked": outcome.get("semantic_blocked"),
            "semantic_stage": outcome.get("semantic_stage"),
            "summaries_written": outcome.get("summaries_written"),
            "summary_chunks_attempted": outcome.get("summary_chunks_attempted"),
            "summary_missing_chunks": outcome.get("summary_missing_chunks"),
            "total_embedding_units": outcome.get("total_embedding_units"),
            "semantic_error": (
                "The required semantic update did not complete."
                if outcome.get("semantic_error")
                else None
            ),
            "semantic_blocker": outcome.get("semantic_blocker"),
            "semantic_paths_queued": outcome.get("semantic_paths_queued"),
            "semantic_indexer_present": outcome.get("semantic_indexer_present"),
            "merge_note": merge_note,
            "cancelled": True,
        }
        return _call_tool_result(payload)

    from mcp_server.cli.tool_handlers import _add_unparsed

    if file_scope:
        if outcome.get("mutation_performed") and not outcome.get("indexed_files"):
            outcome["message"] = "File unchanged; index generation refreshed"
        _add_unparsed(outcome, repo_resolver, ctx, target_path)
        return _call_tool_result(outcome)
    durable_files = outcome["durable_files"]
    lexical_rows = outcome["lexical_rows"]
    response: dict[str, Any] = {
        "path": str(target_path),
        "mode": "merge",
        "mutation_performed": True,
        "indexed_files": outcome.get("indexed_files"),
        "ignored_files": outcome.get("ignored_files"),
        "failed_files": outcome.get("failed_files"),
        "total_files": outcome.get("total_files"),
        "by_language": outcome.get("by_language"),
        "lexical_rows": lexical_rows,
        "durable_files": durable_files,
        "semantic_indexed": outcome.get("semantic_indexed"),
        "semantic_failed": outcome.get("semantic_failed"),
        "semantic_skipped": outcome.get("semantic_skipped"),
        "semantic_blocked": outcome.get("semantic_blocked"),
        "semantic_stage": outcome.get("semantic_stage"),
        "summaries_written": outcome.get("summaries_written"),
        "summary_chunks_attempted": outcome.get("summary_chunks_attempted"),
        "summary_missing_chunks": outcome.get("summary_missing_chunks"),
        "total_embedding_units": outcome.get("total_embedding_units"),
        "semantic_error": outcome.get("semantic_error"),
        "semantic_blocker": outcome.get("semantic_blocker"),
        "semantic_paths_queued": outcome.get("semantic_paths_queued"),
        "semantic_indexer_present": outcome.get("semantic_indexer_present"),
        "merge_note": (
            "Changed/new files updated; deleted files are not purged — "
            "FileWatcher handles those on next change, or reindex again after deletions."
        ),
    }
    _add_unparsed(response, repo_resolver, ctx, target_path)
    return _call_tool_result(response)
