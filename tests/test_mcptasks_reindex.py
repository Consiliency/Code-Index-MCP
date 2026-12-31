"""Task-backed reindex tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from mcp.types import TaskMetadata

from mcp_server.cli import task_reindex
from mcp_server.cli.task_reindex import _record_reindexed_files, run_reindex_task
from mcp_server.cli.task_runtime import TaskContext
from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.indexing.lock_registry import lock_registry
from mcp_server.storage.mcp_task_registry import MCPTaskRegistry
from mcp_server.storage.repository_registry import RepositoryRegistry
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git, git_head


class _FakeTask:
    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        self._cancelled = False

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def request_cancellation(self) -> None:
        self._cancelled = True


def _checkpoint_snapshot(repo: Path) -> tuple[bytes | None, bytes | None]:
    def read(name: str) -> bytes | None:
        try:
            return (repo / name).read_bytes()
        except FileNotFoundError:
            return None

    return read(".reindex-state"), read(".reindex-state.tmp")


def _without_start_time(
    snapshot: tuple[bytes | None, bytes | None],
) -> tuple[bytes | None, bytes | None]:
    """Drop the save time: the cancelled owner saves the same progress again, later."""
    saved, temporary = snapshot
    if saved is None:
        return snapshot
    state = json.loads(saved)
    del state["started_at"]
    return json.dumps(state).encode(), temporary


def _assert_progress(snapshot: tuple[bytes | None, bytes | None], scope: str) -> None:
    saved, temporary = snapshot
    assert saved is not None, f"{scope} never saved progress"
    state = json.loads(saved)
    paths = {f"{scope}/left/marker.py", f"{scope}/right/marker.py"}
    assert state["last_completed_path"] in paths
    assert set(state["remaining_paths"]) == paths - {state["last_completed_path"]}
    assert temporary is None, "atomic progress save left a temporary checkpoint"


def _checkpoint_observation(snapshot: tuple[bytes | None, bytes | None]) -> dict:
    saved, temporary = snapshot
    state = json.loads(saved) if saved is not None else {}
    return {
        "state_sha256": hashlib.sha256(saved).hexdigest() if saved is not None else None,
        "temporary_sha256": (
            hashlib.sha256(temporary).hexdigest() if temporary is not None else None
        ),
        "last_completed_path": state.get("last_completed_path"),
        "remaining_paths": sorted(state.get("remaining_paths", [])),
    }


def _probe_writer_lock(repo: Path) -> str:
    probe = """
import sys
from pathlib import Path
from mcp_server.indexing.lock_registry import IndexingLockRegistry
try:
    with IndexingLockRegistry().acquire("observer", repo_path=Path(sys.argv[1]), timeout=0):
        print("acquired")
except TimeoutError:
    print("busy")
"""
    child = subprocess.run(
        [sys.executable, "-c", probe, str(repo)],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return child.stdout.strip()


@pytest.mark.asyncio
@pytest.mark.timeout(40)
@pytest.mark.parametrize("cancel_owner", [True, False], ids=["waiting-writer", "late-finalizer"])
async def test_checkpoint_ownership_across_real_reindex_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_owner: bool, record_property
) -> None:
    repo, repo_id = build_temp_repo(tmp_path, "checkpoint-repo")
    registry_file = tmp_path / "registry.json"
    loop = asyncio.get_running_loop()
    progress = {scope: asyncio.Event() for scope in ("first", "second")}
    release = {scope: threading.Event() for scope in progress}
    first_published = asyncio.Event()
    release_finalizer = asyncio.Event()
    contender_blocked = asyncio.Event()
    release_contender = threading.Event()
    jobs: list[asyncio.Task] = []
    scope_id = ContextVar("checkpoint_writer_scope", default="")
    events: list[tuple[str, str]] = []

    def observe_generation() -> tuple:
        entry = RepositoryRegistry(registry_file).get(repo_id)
        assert entry is not None
        readiness = ReadinessClassifier.classify_registered(entry)
        with closing(
            sqlite3.connect(Path(entry.index_path).as_uri() + "?mode=ro", uri=True)
        ) as connection:
            markers = {
                row[0]
                for row in connection.execute(
                    "SELECT relative_path FROM files WHERE relative_path LIKE '%/marker.py'"
                )
            }
        return entry.index_generation, readiness.state.value, entry.staleness_reason, markers

    with boot_test_server(tmp_path, [repo]) as server:

        def admit(*scopes: str) -> None:
            """Commit scopes and register the index as current without their rows.

            A staged build reads the committed snapshot, not untracked files, and
            publishes only when every committed source is indexed.
            """
            for scope in scopes:
                for name in ("left", "right"):
                    marker = repo / scope / name / "marker.py"
                    marker.parent.mkdir(parents=True)
                    marker.write_text(f"{scope}_{name} = 1\n")
            git(repo, "add", *scopes)
            git(repo, "commit", "-m", "Add scoped writer fixtures")
            server.registry.update_git_state(repo_id)
            server.registry.update_indexed_commit(repo_id, git_head(repo), branch="main")

        # The waiting-writer case never publishes, so both scopes start uncovered.
        # Otherwise the first writer must publish before the second scope exists.
        admit(*(progress if cancel_owner else ("first",)))
        initial_generation, readiness, _, markers = await asyncio.to_thread(observe_generation)
        assert readiness == "ready"
        assert not markers

        index_directory = server.dispatcher.index_directory

        def pause_after_progress(ctx, target_path, *, progress_callback, **kwargs):
            assert ctx.staging, "writer did not enter the real staged mutation"
            scope = target_path.name
            paused = False

            def observe(update: dict) -> None:
                nonlocal paused
                progress_callback(update)
                if update["stage"] == "cancelled":
                    events.append((scope, "cancelled-stage"))
                if update.get("last_progress_path") and not paused:
                    paused = True
                    loop.call_soon_threadsafe(progress[scope].set)
                    assert release[scope].wait(12), f"{scope} progress barrier timed out"

            return index_directory(ctx, target_path, progress_callback=observe, **kwargs)

        monkeypatch.setattr(server.dispatcher, "index_directory", pause_after_progress)
        save_checkpoint = task_reindex.save
        clear_checkpoint = task_reindex.clear_checkpoint

        def observed_save(*args, **kwargs) -> None:
            save_checkpoint(*args, **kwargs)
            events.append((scope_id.get(), "save"))

        def observed_clear(*args, **kwargs) -> None:
            clear_checkpoint(*args, **kwargs)
            events.append((scope_id.get(), "clear"))

        monkeypatch.setattr(task_reindex, "save", observed_save)
        monkeypatch.setattr(task_reindex, "clear_checkpoint", observed_clear)
        # A real nonblocking attempt distinguishes contention from merely
        # entering the acquire wrapper.
        with lock_registry.acquire(repo_id, repo_path=repo):
            canonical = lock_registry._locks[str(repo.resolve())]

        class ObservedLock:
            def acquire(self, *, timeout: float) -> bool:
                acquired = canonical.acquire(blocking=False)
                if not acquired:
                    assert cancel_owner and scope_id.get() == "second"
                    loop.call_soon_threadsafe(contender_blocked.set)
                    assert release_contender.wait(12), "contender release timed out"
                    acquired = canonical.acquire(timeout=timeout)
                if acquired:
                    events.append((scope_id.get(), "lock"))
                return acquired

            def release(self) -> None:
                canonical.release()

        monkeypatch.setitem(lock_registry._locks, str(repo.resolve()), ObservedLock())

        tasks = MCPTaskRegistry()

        async def start(scope: str) -> TaskContext:
            target = repo / scope
            ctx = await asyncio.to_thread(server.repo_resolver.resolve_ready, target)
            assert ctx is not None, f"{scope} could not resolve a ready generation"
            task = TaskContext(await tasks.create_task(TaskMetadata(), scope), tasks)

            async def run():
                # Delay the async continuation at the real thread-return seam,
                # after the first staged mutation has released the writer lock.
                token = scope_id.set(scope)
                try:
                    return await run_reindex_task(
                        task=task,
                        registry=tasks,
                        dispatcher=server.dispatcher,
                        ctx=ctx,
                        active_store=ctx.sqlite_store,
                        target_path=target,
                        requested_path=scope,
                        repo_resolver=server.repo_resolver,
                    )
                finally:
                    scope_id.reset(token)

            jobs.append(asyncio.create_task(run(), name=scope))
            return task

        async def wait_for_writer(event: asyncio.Event, job: asyncio.Task) -> None:
            witness = asyncio.create_task(event.wait())
            try:
                done, _ = await asyncio.wait(
                    {witness, job}, timeout=8, return_when=asyncio.FIRST_COMPLETED
                )
                if job in done:
                    job.result()
                    pytest.fail(f"{job.get_name()} returned before its barrier")
                assert witness in done, f"{job.get_name()} barrier timed out"
            finally:
                witness.cancel()
                await asyncio.gather(witness, return_exceptions=True)

        real_run_sync = task_reindex.anyio.to_thread.run_sync

        async def hold_first_continuation(func, *args, **kwargs):
            result = await real_run_sync(func, *args, **kwargs)
            if (
                getattr(func, "__name__", None) == "mutate"
                and asyncio.current_task().get_name() == "first"
            ):
                first_published.set()
                await asyncio.wait_for(release_finalizer.wait(), 12)
            return result

        if not cancel_owner:
            monkeypatch.setattr(task_reindex.anyio.to_thread, "run_sync", hold_first_continuation)

        try:
            first = await start("first")
            await wait_for_writer(progress["first"], jobs[0])
            assert await asyncio.to_thread(_probe_writer_lock, repo) == "busy"
            first_checkpoint = await asyncio.to_thread(_checkpoint_snapshot, repo)
            _assert_progress(first_checkpoint, "first")
            if cancel_owner:
                first_checkpoint = _without_start_time(first_checkpoint)
                await start("second")
                await wait_for_writer(contender_blocked, jobs[1])
                held_checkpoint = _without_start_time(
                    await asyncio.to_thread(_checkpoint_snapshot, repo)
                )
                assert held_checkpoint == first_checkpoint
                await tasks.request_cancellation(first.task_id)
                first.request_cancellation()
                release["first"].set()
                first_result = await asyncio.wait_for(jobs[0], 8)
                assert first_result.structured_content["cancelled"] is True
                payload = first_result.structured_content
                assert payload.get("generation_published") is not True
                generation, state, reason, markers = await asyncio.to_thread(observe_generation)
                assert payload["mutation_performed"] is (reason == "partial_index_failure")
                assert generation == initial_generation
                assert not any(path.startswith("first/") for path in markers)
                assert ("first", "cancelled-stage") in events
                settled_checkpoint = _without_start_time(
                    await asyncio.to_thread(_checkpoint_snapshot, repo)
                )
                # The cancelled writer left the index in service, so the waiting one is
                # admitted. Its scope does not cover the commit: it publishes nothing.
                assert state == "ready" and reason == "partial_index_failure"
                release_contender.set()
                release["second"].set()
                (second_result,) = await asyncio.gather(jobs[1], return_exceptions=True)
                assert second_result.is_error and progress["second"].is_set()
                final_generation, _, _, final_markers = await asyncio.to_thread(observe_generation)
                assert final_generation == initial_generation
                assert not final_markers
                reacquired = await asyncio.to_thread(_probe_writer_lock, repo)
                assert reacquired == "acquired"
                assert (
                    held_checkpoint == first_checkpoint
                ), "waiting writer changed checkpoint files"
                assert settled_checkpoint == first_checkpoint
                record_property(
                    "tasks_observation",
                    {
                        "observation_ids": {
                            "writer": "waiting-writer:first-progress",
                            "reader": "waiting-writer:final-checkpoint-and-generation",
                            "contender": "waiting-writer:second-failure",
                            "retrieval": "waiting-writer:first-worker-return",
                        },
                        "contender_disposition": "failed",
                        "checkpoints": [
                            _checkpoint_observation(snapshot)
                            for snapshot in (first_checkpoint, held_checkpoint, settled_checkpoint)
                        ],
                        "generations": [initial_generation, final_generation],
                        "checkpoint_unchanged": held_checkpoint == first_checkpoint,
                        "generation_unchanged": generation == initial_generation,
                        "unpublished_marker_absent": "first/left/marker.py" not in markers,
                        "fence_reacquired": reacquired == "acquired",
                    },
                )
            else:
                release["first"].set()
                await wait_for_writer(first_published, jobs[0])
                g1, state, _, markers = await asyncio.to_thread(observe_generation)
                assert g1 != initial_generation and state == "ready"
                assert markers == {"first/left/marker.py", "first/right/marker.py"}
                assert await asyncio.to_thread(_checkpoint_snapshot, repo) == (None, None)
                await asyncio.to_thread(admit, "second")
                admitted, state, _, unchanged = await asyncio.to_thread(observe_generation)
                assert state == "ready" and unchanged == markers
                await start("second")
                await wait_for_writer(progress["second"], jobs[1])
                assert await asyncio.to_thread(_probe_writer_lock, repo) == "busy"
                before = await asyncio.to_thread(_checkpoint_snapshot, repo)
                _assert_progress(before, "second")
                release_finalizer.set()
                assert (await asyncio.wait_for(jobs[0], 8)).structured_content["mutation_performed"]
                after = await asyncio.to_thread(_checkpoint_snapshot, repo)
                release["second"].set()
                assert (await asyncio.wait_for(jobs[1], 8)).structured_content["mutation_performed"]
                g2, state, _, markers = await asyncio.to_thread(observe_generation)
                assert g2 not in (g1, admitted) and state == "ready"
                final_checkpoint = await asyncio.to_thread(_checkpoint_snapshot, repo)
                assert final_checkpoint == (None, None)
                assert markers == {
                    f"{scope}/{part}/marker.py"
                    for scope in ("first", "second")
                    for part in ("left", "right")
                }
                reacquired = await asyncio.to_thread(_probe_writer_lock, repo)
                assert reacquired == "acquired"
                assert after == before, "first finalizer changed second writer's checkpoint files"
                assert events.index(("first", "clear")) < events.index(("second", "lock"))
                record_property(
                    "tasks_observation",
                    {
                        "observation_ids": {
                            "writer": "late-finalizer:second-progress",
                            "reader": "late-finalizer:final-checkpoint-and-generation",
                            "contender": "late-finalizer:second-lock-after-clear",
                            "retrieval": "late-finalizer:first-worker-return",
                        },
                        "checkpoints": [
                            _checkpoint_observation(snapshot)
                            for snapshot in (before, after, final_checkpoint)
                        ],
                        "generations": [initial_generation, g1, g2],
                        "checkpoint_unchanged": after == before,
                        "owner_clear_preceded_next_lock": (
                            events.index(("first", "clear")) < events.index(("second", "lock"))
                        ),
                        "generation_published": (
                            g2 not in (g1, admitted) and "second/left/marker.py" in markers
                        ),
                        "fence_reacquired": reacquired == "acquired",
                    },
                )
        finally:
            release_contender.set()
            for gate in release.values():
                gate.set()
            release_finalizer.set()
            await asyncio.gather(*jobs, return_exceptions=True)


class _FakeDispatcher:
    def __init__(self, *, cancel_on_start: bool = False) -> None:
        self.cancel_on_start = cancel_on_start

    def index_directory(
        self, ctx, target_path, recursive=True, progress_callback=None, cancel_check=None
    ):
        files = sorted(path for path in target_path.rglob("*.py"))
        if self.cancel_on_start and cancel_check is not None and cancel_check():
            return {
                "cancelled": True,
                "indexed_files": 0,
                "ignored_files": 0,
                "failed_files": 0,
                "total_files": len(files),
                "by_language": {"python": len(files)},
                "semantic_indexed": 0,
                "semantic_failed": 0,
                "semantic_skipped": 0,
                "semantic_blocked": 0,
                "semantic_stage": "cancelled",
                "summaries_written": 0,
                "summary_chunks_attempted": 0,
                "summary_missing_chunks": 0,
                "total_embedding_units": 0,
                "semantic_error": None,
                "semantic_blocker": None,
                "semantic_paths_queued": 0,
                "semantic_indexer_present": False,
            }
        for file_path in files:
            if progress_callback is not None:
                progress_callback(
                    {
                        "stage": "lexical_walking",
                        "last_progress_path": str(file_path),
                        "semantic_stage": "not_run",
                    }
                )
        return {
            "indexed_files": len(files),
            "ignored_files": 0,
            "failed_files": 0,
            "total_files": len(files),
            "by_language": {"python": len(files)},
            "semantic_indexed": 0,
            "semantic_failed": 0,
            "semantic_skipped": 0,
            "semantic_blocked": 0,
            "semantic_stage": "skipped",
            "summaries_written": 0,
            "summary_chunks_attempted": 0,
            "summary_missing_chunks": 0,
            "total_embedding_units": 0,
            "semantic_error": None,
            "semantic_blocker": None,
            "semantic_paths_queued": len(files),
            "semantic_indexer_present": False,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "semantic_failed", "semantic_blocked", "unchanged"])
async def test_file_task_preserves_failure_and_unchanged_result(tmp_path, failure):
    from mcp_server.dispatcher.dispatcher_enhanced import IndexResult, IndexResultStatus

    target = tmp_path / "example.py"
    target.write_text("value = 1\n")
    registry = MCPTaskRegistry()
    state = await registry.create_task(TaskMetadata())
    task = _FakeTask(state.task_id)
    store = MagicMock()
    store.path_resolver.normalize_path.return_value = "example.py"
    store._get_connection.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (
        1,
    )
    ctx = SimpleNamespace(repo_id="repo-1", workspace_root=tmp_path, sqlite_store=store)
    status = (
        IndexResultStatus.SKIPPED_UNCHANGED
        if failure == "unchanged"
        else (IndexResultStatus.ERROR if failure == "error" else IndexResultStatus.INDEXED)
    )
    dispatcher = MagicMock()
    dispatcher.index_file.return_value = IndexResult(
        status,
        target,
        None,
        None,
        semantic={failure: 1} if failure.startswith("semantic_") else None,
    )
    arguments = dict(
        task=task,
        registry=registry,
        dispatcher=dispatcher,
        ctx=ctx,
        active_store=store,
        target_path=target,
        requested_path=str(target),
    )
    if failure == "unchanged":
        result = await run_reindex_task(**arguments)
        assert result.structured_content["indexed_files"] == 0
        assert result.structured_content["mutation_performed"] is False
    else:
        result = await run_reindex_task(**arguments)
        assert result.is_error is True
        assert result.structured_content["code"] == "reindex_failed"
        assert result.structured_content["mutation_performed"] is False
        store._get_connection.assert_not_called()
        assert (tmp_path / ".reindex-state").exists()


@pytest.mark.asyncio
async def test_run_reindex_task_returns_merge_payload_and_clears_checkpoint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("print('a')\n", encoding="utf-8")
    (repo / "b.py").write_text("print('b')\n", encoding="utf-8")

    registry = MCPTaskRegistry()
    task_state = await registry.create_task(TaskMetadata())
    task = _FakeTask(task_state.task_id)
    active_store = MagicMock()
    active_store.ensure_repository_row.return_value = "repo-row"
    active_store.rebuild_fts_code.return_value = 2
    active_store.path_resolver.normalize_path.return_value = "."
    active_store._get_connection.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (
        2,
    )
    ctx = SimpleNamespace(repo_id="repo-1", workspace_root=repo, sqlite_store=active_store)

    result = await run_reindex_task(
        task=task,
        registry=registry,
        dispatcher=_FakeDispatcher(),
        ctx=ctx,
        active_store=active_store,
        target_path=repo,
        requested_path=None,
    )

    payload = result.structured_content
    assert payload["mode"] == "merge"
    assert payload["mutation_performed"] is True
    assert payload["indexed_files"] == 2
    assert payload["durable_files"] == 2
    assert not (repo / ".reindex-state").exists()


@pytest.mark.asyncio
async def test_run_reindex_task_marks_terminal_payload_cancelled(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("print('a')\n", encoding="utf-8")

    registry = MCPTaskRegistry()
    task_state = await registry.create_task(TaskMetadata())
    await registry.request_cancellation(task_state.task_id)
    task = _FakeTask(task_state.task_id)
    active_store = MagicMock()
    active_store.ensure_repository_row.return_value = "repo-row"
    ctx = SimpleNamespace(repo_id="repo-1", workspace_root=repo)

    result = await run_reindex_task(
        task=task,
        registry=registry,
        dispatcher=_FakeDispatcher(cancel_on_start=True),
        ctx=ctx,
        active_store=active_store,
        target_path=repo,
        requested_path=None,
    )

    payload = result.structured_content
    assert payload["cancelled"] is True
    record = await registry.get_record(task_state.task_id)
    assert record.task.status == "cancelled"
    assert record.finished_at is None


@pytest.mark.asyncio
async def test_run_reindex_task_rejects_path_outside_selected_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside.py"
    repo.mkdir()
    outside.write_text("pass\n", encoding="utf-8")

    registry = MCPTaskRegistry()
    task_state = await registry.create_task(TaskMetadata())
    task = _FakeTask(task_state.task_id)
    dispatcher = MagicMock()
    active_store = MagicMock()
    ctx = SimpleNamespace(repo_id="repo-1", workspace_root=repo)

    result = await run_reindex_task(
        task=task,
        registry=registry,
        dispatcher=dispatcher,
        ctx=ctx,
        active_store=active_store,
        target_path=outside,
        requested_path=str(outside),
    )

    assert result.is_error is True
    assert result.structured_content["code"] == "path_outside_selected_repository"
    assert result.structured_content["mutation_performed"] is False
    dispatcher.index_file.assert_not_called()
    dispatcher.index_directory.assert_not_called()
    active_store.store_file.assert_not_called()
    record = await registry.get_record(task_state.task_id)
    assert record.task.status == "working"


def test_record_reindexed_files_skips_foreign_symlink(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside.py"
    repo.mkdir()
    outside.write_text("pass\n", encoding="utf-8")
    link = repo / "linked.py"
    link.symlink_to(outside)
    active_store = MagicMock()
    active_store.ensure_repository_row.return_value = "repo-row"

    recorded = _record_reindexed_files(active_store, repo, link)

    assert recorded == 0
    active_store.store_file.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.timeout(35)
async def test_checkpoint_cleanup_failure_after_file_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property
) -> None:
    from mcp_server.cli import stdio_runner
    from mcp_server.cli.handshake import HandshakeGate
    from tests.test_mcp2_stdio_wire import _connected

    repo, repo_id = build_temp_repo(tmp_path, "cleanup-after-publish")
    target = repo / "added.py"
    registry = MCPTaskRegistry()

    def read_published() -> tuple[str, bool]:
        entry = RepositoryRegistry(tmp_path / "registry.json").get(repo_id)
        with closing(sqlite3.connect(Path(entry.index_path).as_uri() + "?mode=ro", uri=True)) as db:
            match = db.execute(
                "SELECT 1 FROM files WHERE relative_path = ?", (target.name,)
            ).fetchone()
        return entry.index_generation, bool(match)

    at_cleanup = []
    with boot_test_server(tmp_path, [repo]) as server:
        target.write_text("added = True\n")
        git(repo, "add", target.name)
        git(repo, "commit", "-m", "Add marker for published generation")
        server.registry.update_git_state(repo_id)
        server.registry.update_indexed_commit(repo_id, git_head(repo), branch="main")
        before = read_published()

        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == repo / ".reindex-state":
                assert path.is_file()
                at_cleanup.append(read_published())
                raise PermissionError("fixture checkpoint unlink failure")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        for name, value in {
            "dispatcher": server.dispatcher,
            "_repo_resolver": server.repo_resolver,
            "sqlite_store": None,
            "_gate": HandshakeGate(secret=""),
            "_task_registry": registry,
        }.items():
            monkeypatch.setattr(stdio_runner, name, value)

        async with _connected(registry=registry, raw_stdio=True) as (wire, _):
            admission = await wire.request(
                "tools/call",
                {
                    "name": "reindex",
                    "arguments": {"path": str(target)},
                    "task": {},
                },
            )
            task_id = admission["result"]["task"]["taskId"]
            retrieval = await wire.request("tasks/result", {"taskId": task_id})
            terminal = await wire.request("tasks/get", {"taskId": task_id})
        after = read_published()

    assert before[0] and after[0] and before[0] != after[0]
    assert not before[1] and after[1] and at_cleanup == [after]
    result = retrieval["result"]
    assert result["isError"] is True
    assert result["_meta"]["io.modelcontextprotocol/related-task"]["taskId"] == task_id
    assert terminal["result"]["status"] == "failed"
    assert result["structuredContent"] == {
        "error": "Tool execution failed: reindex",
        "details": "The server could not complete the tool call.",
        "tool": "reindex",
    }
    record_property(
        "tasks_observation",
        {
            "request_ids": [frame["id"] for frame in (admission, retrieval, terminal)],
            "observation_ids": {
                "writer": "cleanup:checkpoint-unlink",
                "reader": "cleanup:fresh-registry-and-sqlite",
                "retrieval": "cleanup:tasks-result",
            },
            "before": list(before),
            "at_cleanup": list(at_cleanup[0]),
            "after": list(after),
            "related_task": True,
            "terminal": "failed",
            "generic_error": True,
        },
    )
