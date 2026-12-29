"""Task-backed write_summaries tests."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import TaskMetadata

from mcp_server.cli import stdio_runner, task_write_summaries
from mcp_server.cli.handshake import HandshakeGate
from mcp_server.cli.task_runtime import TaskRuntime
from mcp_server.cli.task_write_summaries import run_write_summaries_task
from mcp_server.indexing.lock_registry import (
    clear_rebuild_owner,
    lock_registry,
    record_rebuild_owner,
)
from mcp_server.indexing.summarization import (
    ComprehensiveChunkWriter,
    FileBatchSummarizer,
    SummaryGenerationResult,
)
from mcp_server.indexing.summary_decisions import SummaryWork
from mcp_server.storage.mcp_task_registry import MCPTaskRegistry
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo
from tests.test_issue_145_serve_during_rebuild import _seed_chunk
from tests.test_mcp2_stdio_wire import _connected
from tests.test_mcptasks_reindex import _probe_writer_lock


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flag", "code"),
    [("write_busy", "writer_busy"), ("write_fenced", "rebuild_in_progress")],
)
async def test_cancelled_summary_retrieves_refusal_with_own_commits(monkeypatch, flag, code):
    entered = asyncio.Event()
    release = asyncio.Event()
    partial = SummaryGenerationResult(
        chunks_attempted=1,
        summaries_written=1,
        remaining_chunks=2,
        summaries_committed=1,
    )
    refusal = SummaryGenerationResult(
        chunks_attempted=2,
        summaries_written=2,
        remaining_chunks=2,
        **{flag: True},
    )
    calls = 0

    async def process(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return partial
        entered.set()
        await release.wait()
        return refusal

    monkeypatch.setattr(
        task_write_summaries,
        "ComprehensiveChunkWriter",
        lambda **kwargs: SimpleNamespace(process_scope=process),
    )
    monkeypatch.setattr(
        task_write_summaries.Settings,
        "from_environment",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "fixture",
            get_profile_summarization_config=lambda _: {},
        ),
    )
    registry = MCPTaskRegistry()
    runtime = TaskRuntime(registry)

    async def work(task):
        return await run_write_summaries_task(
            task=task,
            registry=registry,
            active_store=SimpleNamespace(db_path="fixture.db"),
            current_session=None,
            client_name=None,
            limit_arg=5,
            model_used="fixture",
        )

    async with runtime.running():
        task_id = (await runtime.run_task(TaskMetadata(), work)).task.task_id
        try:
            await asyncio.wait_for(entered.wait(), 3)
            cancelled = await registry.request_cancellation(task_id)
        finally:
            release.set()
    settled = await registry.get_record(task_id)
    assert settled.task == cancelled
    assert settled.task.status == "cancelled"
    assert settled.terminal_result.is_error is True
    outcome = settled.terminal_result.structured_content
    assert outcome["code"] == code
    assert outcome["chunks_summarized"] == 1
    assert outcome["summaries_committed"] == 1


class _FakeTask:
    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        self._cancelled = False
        self.status_messages: list[str] = []

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def request_cancellation(self) -> None:
        self._cancelled = True

    async def update_status(self, message: str) -> None:
        self.status_messages.append(message)


@pytest.mark.asyncio
@pytest.mark.timeout(35)
@pytest.mark.parametrize(
    "outcome",
    [
        "commit-during-drain",
        "rollback-during-drain",
        "identical-keys",
        "writer-busy",
        "rebuild-fenced",
        "zero-work",
    ],
)
async def test_real_summary_batch_fence_and_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, record_property
) -> None:
    zero_work = outcome == "zero-work"
    files = {name: f"def {name[:-3]}():\n    return 1\n" for name in ("a.py", "z.py")}
    repo, repo_id = build_temp_repo(tmp_path, "summary-fence", seed_files=files)
    provider_called = threading.Event()
    provider_parked = threading.Event()
    release_provider = threading.Event()
    first_insert = threading.Event()
    release_transaction = threading.Event()
    instances: list[ComprehensiveChunkWriter] = []
    real_persist = FileBatchSummarizer._persist_summary

    async def provider(self, file_id, file_path, file_content, chunks, symbol_map):
        provider_called.set()
        assert not zero_work, "zero-work fixture called the provider"
        if Path(file_path).name == "z.py":
            assert {chunk["chunk_id"] for chunk in chunks} == {"target-1", "target-2"}
            provider_parked.set()
            assert await asyncio.to_thread(release_provider.wait, 10), "provider release timed out"
        return [
            SimpleNamespace(chunk_id=chunk["chunk_id"], summary=f"request:{chunk['chunk_id']}")
            for chunk in chunks
        ]

    def pause_in_transaction(self, **fields):
        if fields["chunk_hash"] == "target-2" and outcome == "rollback-during-drain":
            raise RuntimeError("fixture transaction failure")
        stored = real_persist(self, **fields)
        if fields["chunk_hash"] == "target-1":
            first_insert.set()
            assert release_transaction.wait(10), "transaction release timed out"
        return stored

    def make_writer(**kwargs) -> ComprehensiveChunkWriter:
        writer = ComprehensiveChunkWriter(**kwargs)
        instances.append(writer)
        return writer

    monkeypatch.setattr(task_write_summaries, "ComprehensiveChunkWriter", make_writer)
    monkeypatch.setattr(
        task_write_summaries.Settings,
        "from_environment",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "fixture-profile",
            get_profile_summarization_config=lambda _: {},
        ),
    )
    monkeypatch.setattr(ComprehensiveChunkWriter, "can_summarize", lambda self: True)
    monkeypatch.setattr(FileBatchSummarizer, "_get_model_name", lambda self, **kw: "fixture-model")
    monkeypatch.setattr(FileBatchSummarizer, "_call_batch_api", provider)
    monkeypatch.setattr(FileBatchSummarizer, "_persist_summary", pause_in_transaction)

    with boot_test_server(tmp_path, [repo]) as server:
        entry = server.registry.get(repo_id)
        published = Path(entry.index_path)
        store = server.store_registry.get(repo_id)
        target_file_id = None
        if zero_work:
            with closing(sqlite3.connect(published.as_uri() + "?mode=ro", uri=True)) as reader:
                (file_id,) = reader.execute(
                    "SELECT id FROM files WHERE relative_path = 'a.py'"
                ).fetchone()
        else:
            file_id, _ = _seed_chunk(published, "a.py", "earlier")
            target_file_id, _ = _seed_chunk(published, "z.py", "target-1")
            _seed_chunk(published, "z.py", "target-2")
        store.store_chunk_summary(
            "preexisting",
            file_id,
            1,
            2,
            "fixture:prior",
            "fixture-model",
            profile_id="prior-profile",
            prompt_fingerprint="prior-prompt",
        )
        fence = server.repo_resolver.generation_write_fence(repo_id, entry, repo)
        registry = MCPTaskRegistry()
        admitted = threading.Event()
        retrieve = threading.Event()
        task_id = ""

        def read_rows() -> dict[str, tuple]:
            with closing(sqlite3.connect(published.as_uri() + "?mode=ro", uri=True)) as connection:
                return {
                    chunk: (text, profile, prompt)
                    for chunk, text, profile, prompt in connection.execute(
                        "SELECT chunk_hash, summary_text, profile_id, prompt_fingerprint "
                        "FROM chunk_summaries"
                    )
                }

        async def handle_write_summaries(**kwargs):
            async def work(task):
                return await run_write_summaries_task(
                    task=task,
                    registry=registry,
                    active_store=store,
                    current_session=None,
                    client_name=None,
                    limit_arg=4,
                    model_used="fixture-model",
                    write_fence=fence,
                )

            return await kwargs["request_experimental"].run_task(work)

        monkeypatch.setattr(stdio_runner, "_gate", HandshakeGate(secret=""))
        monkeypatch.setattr(stdio_runner, "dispatcher", object())
        monkeypatch.setattr(
            stdio_runner.tool_handlers, "handle_write_summaries", handle_write_summaries
        )

        async def serve():
            nonlocal task_id
            async with _connected(registry=registry, raw_stdio=True) as (wire, _):
                admission = await wire.request(
                    "tools/call",
                    {
                        "name": "write_summaries",
                        "arguments": {},
                        "task": {},
                    },
                )
                task_id = admission["result"]["task"]["taskId"]
                admitted.set()
                assert await asyncio.to_thread(retrieve.wait, 12)
                retrieval = await wire.request("tasks/result", {"taskId": task_id})
                terminal = await wire.request("tasks/get", {"taskId": task_id})
                return admission, retrieval, terminal

        def execute():
            return asyncio.run(serve())

        def fill_identical_keys(prompt: str) -> None:
            with fence() as allowed:
                assert allowed
                for chunk in ("target-1", "target-2"):
                    store.store_chunk_summary(
                        chunk,
                        target_file_id,
                        1,
                        2,
                        f"competitor:{chunk}",
                        "other-model",
                        is_authoritative=True,
                        profile_id="fixture-profile",
                        prompt_fingerprint=prompt,
                    )

        refusal = {
            "writer-busy": "writer_busy",
            "rebuild-fenced": "rebuild_in_progress",
        }.get(outcome)
        competing_writer = ExitStack()
        parked_contender = transaction_contender = None
        if zero_work:
            before = await asyncio.to_thread(read_rows)
            assert before == {"preexisting": ("fixture:prior", "prior-profile", "prior-prompt")}
        job = asyncio.create_task(asyncio.to_thread(execute))
        try:
            assert await asyncio.to_thread(admitted.wait, 7), "task was not admitted"
            if not zero_work:
                assert await asyncio.to_thread(provider_parked.wait, 7), "provider did not park"
                before = await asyncio.to_thread(read_rows)
                assert set(before) == {"preexisting", "earlier"}
                assert before["preexisting"] == ("fixture:prior", "prior-profile", "prior-prompt")
                assert before["earlier"][:2] == ("request:earlier", "fixture-profile")
                assert before["earlier"][2]
                parked_contender = await asyncio.to_thread(_probe_writer_lock, repo)
                assert parked_contender == "acquired"
                transaction_contender = None
                if outcome == "identical-keys":
                    await asyncio.to_thread(fill_identical_keys, before["earlier"][2])
                    competitor_rows = await asyncio.to_thread(read_rows)
                    assert competitor_rows == {
                        **before,
                        **{
                            chunk: (f"competitor:{chunk}", "fixture-profile", before["earlier"][2])
                            for chunk in ("target-1", "target-2")
                        },
                    }
                    await registry.request_cancellation(task_id)
                if refusal:
                    competing_writer.enter_context(lock_registry.acquire(repo_id, repo_path=repo))
                    if outcome == "rebuild-fenced":
                        owner = record_rebuild_owner(
                            repo,
                            registration_id=entry.registration_id,
                            published_generation=entry.index_generation,
                            target_commit=entry.current_commit,
                        )
                        assert owner is not None
                        competing_writer.callback(clear_rebuild_owner, repo, owner["token"])
                    transaction_contender = await asyncio.to_thread(_probe_writer_lock, repo)
                    assert transaction_contender == "busy"
                    await registry.request_cancellation(task_id)
                release_provider.set()
                if outcome != "identical-keys" and not refusal:
                    assert await asyncio.to_thread(
                        first_insert.wait, 7
                    ), "transaction did not reach insert"
                    transaction_contender = await asyncio.to_thread(_probe_writer_lock, repo)
                    assert transaction_contender == "busy"
                    await registry.request_cancellation(task_id)
                    assert (
                        await asyncio.to_thread(read_rows) == before
                    ), "part of the target batch leaked"
        finally:
            release_provider.set()
            release_transaction.set()
            retrieve.set()
            try:
                admission, retrieval, terminal = await asyncio.wait_for(asyncio.shield(job), 14)
            finally:
                competing_writer.close()
                for writer in instances:
                    if writer._sqlite_store is not None:
                        writer._sqlite_store.close()

        after = await asyncio.to_thread(read_rows)
        final_contender = await asyncio.to_thread(_probe_writer_lock, repo)
        assert final_contender == "acquired"
        assert terminal["result"]["status"] == ("completed" if zero_work else "cancelled")
        result = retrieval["result"]
        assert result["_meta"]["io.modelcontextprotocol/related-task"] == {"taskId": task_id}
        assert terminal["result"]["taskId"] == task_id
        assert result["isError"] is bool(refusal)
        assert result["structuredContent"].get("code") == refusal
        if zero_work:
            assert after == before and not provider_called.is_set() and not first_insert.is_set()
            assert result["structuredContent"]["chunks_summarized"] == 0
            assert result["structuredContent"]["persisted"] is False
        elif refusal:
            assert not first_insert.is_set()
            assert after == before
            assert result["structuredContent"]["chunks_summarized"] == 1
            assert result["structuredContent"]["summaries_committed"] == 1
        elif outcome == "identical-keys":
            assert not first_insert.is_set()
            assert after == competitor_rows
            assert (
                result["structuredContent"]["chunks_summarized"] == 1
            ), "count included competitor rows"
        elif outcome == "rollback-during-drain":
            assert after == before
            assert result["structuredContent"]["chunks_summarized"] == 1
        else:
            assert after == {
                **before,
                **{
                    chunk: (f"request:{chunk}", "fixture-profile", before["earlier"][2])
                    for chunk in ("target-1", "target-2")
                },
            }
            assert result["structuredContent"]["chunks_summarized"] == 3
        if not refusal and not zero_work:
            assert result["structuredContent"]["cancelled"] is True

        record_property(
            "tasks_observation",
            {
                "observation_ids": {
                    "writer": f"summary-{outcome}:batch",
                    "reader": f"summary-{outcome}:fresh-sqlite",
                    "contender": f"summary-{outcome}:independent-lock",
                    "retrieval": f"summary-{outcome}:tasks-result",
                },
                "request_ids": [admission["id"], retrieval["id"], terminal["id"]],
                "related_task": result["_meta"]["io.modelcontextprotocol/related-task"]["taskId"]
                == task_id,
                "terminal": terminal["result"]["status"],
                "is_error": result["isError"],
                "domain_code": result["structuredContent"].get("code"),
                "committed": result["structuredContent"]["chunks_summarized"],
                "persisted": result["structuredContent"].get("persisted"),
                "before_rows": {key: value[0] for key, value in before.items()},
                "after_rows": {key: value[0] for key, value in after.items()},
                "provider_contender": parked_contender,
                "transaction_contender": transaction_contender,
                "final_contender": final_contender,
            },
        )


@pytest.mark.asyncio
async def test_run_write_summaries_task_returns_sync_shaped_payload() -> None:
    registry = MCPTaskRegistry()
    task_state = await registry.create_task(TaskMetadata())
    task = _FakeTask(task_state.task_id)
    active_store = SimpleNamespace(db_path="/tmp/code_index.db")

    with (
        patch("mcp_server.cli.task_write_summaries.Settings.from_environment") as settings_factory,
        patch("mcp_server.cli.task_write_summaries.ComprehensiveChunkWriter") as writer_cls,
    ):
        settings_factory.return_value = SimpleNamespace(
            semantic_default_profile="legacy-default",
            get_semantic_default_profile=lambda: "oss_high",
            get_profile_summarization_config=lambda _profile: {},
        )
        writer = MagicMock()
        writer.process_scope = AsyncMock(
            return_value=SummaryGenerationResult(
                chunks_attempted=3,
                summaries_written=3,
                summaries_committed=3,
                remaining_chunks=0,
            )
        )
        writer_cls.return_value = writer

        result = await run_write_summaries_task(
            task=task,
            registry=registry,
            active_store=active_store,
            current_session=None,
            client_name=None,
            limit_arg=10,
            model_used="gpt-test",
        )
        assert writer_cls.call_args.kwargs["summarization_config"]["profile_id"] == "oss_high"

    payload = result.structured_content
    assert payload["chunks_summarized"] == 3
    assert payload["summary_chunks_attempted"] == 3
    assert payload["summary_missing_chunks"] == 0
    assert payload["persisted"] is True


@pytest.mark.asyncio
async def test_run_write_summaries_task_records_cancelled_terminal_result() -> None:
    registry = MCPTaskRegistry()
    task_state = await registry.create_task(TaskMetadata())
    await registry.request_cancellation(task_state.task_id)
    task = _FakeTask(task_state.task_id)
    active_store = SimpleNamespace(db_path="/tmp/code_index.db")

    with (
        patch("mcp_server.cli.task_write_summaries.Settings.from_environment") as settings_factory,
        patch("mcp_server.cli.task_write_summaries.ComprehensiveChunkWriter") as writer_cls,
    ):
        settings_factory.return_value = SimpleNamespace(
            semantic_default_profile="oss_high",
            get_semantic_default_profile=lambda: "oss_high",
            get_profile_summarization_config=lambda _profile: {},
        )
        writer = MagicMock()
        writer.process_scope = AsyncMock(
            return_value=replace(
                SummaryGenerationResult(
                    chunks_attempted=1, summaries_written=0, remaining_chunks=5
                ),
                cancelled=True,
            )
        )
        writer_cls.return_value = writer

        result = await run_write_summaries_task(
            task=task,
            registry=registry,
            active_store=active_store,
            current_session=None,
            client_name=None,
            limit_arg=10,
            model_used="gpt-test",
        )

    payload = result.structured_content
    assert payload["cancelled"] is True
    record = await registry.get_record(task_state.task_id)
    assert record.task.status == "cancelled"


@pytest.mark.asyncio
@pytest.mark.timeout(35)
@pytest.mark.parametrize("case", ["sqlite-locked", "writer-busy", "rebuild-fenced"])
async def test_ordinary_and_task_summary_failure_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, record_property
) -> None:
    repo, repo_id = build_temp_repo(tmp_path, "summary-failure-pair")
    registry = MCPTaskRegistry()
    lazy = SimpleNamespace(
        can_summarize=lambda: True,
        _get_model_name=lambda: "fixture-model",
        update_session=lambda _: None,
    )
    observed = []
    with boot_test_server(tmp_path, [repo]) as server, ExitStack() as stack:
        resolver = server.repo_resolver
        if case == "sqlite-locked":
            # A separate rollback-journal database lets the real writer read
            # fail after routing, independently of readiness/store resolution.
            db = tmp_path / "locked.db"
            connection = stack.enter_context(closing(sqlite3.connect(db)))
            assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
            connection.execute("CREATE TABLE marker (value INTEGER)")
            connection.execute("BEGIN EXCLUSIVE")
            ctx = SimpleNamespace(repo_id=repo_id, sqlite_store=SimpleNamespace(db_path=str(db)))
            resolver = SimpleNamespace(resolve=lambda _: ctx)
            fetch = ComprehensiveChunkWriter._fetch_unsummarized_rows

            def observe_read(self, **kwargs):
                try:
                    return fetch(self, **kwargs)
                except sqlite3.OperationalError as exc:
                    assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    observed.append("sqlite_busy")
                    raise

            monkeypatch.setattr(ComprehensiveChunkWriter, "_fetch_unsummarized_rows", observe_read)
            monkeypatch.setattr(ComprehensiveChunkWriter, "can_summarize", lambda self: True)
        else:
            # The existing real-store fence cases establish the refusal source.
            # Here both public routes receive the same handled writer outcome.
            flag = "write_busy" if case == "writer-busy" else "write_fenced"

            async def refuse(self, **kwargs):
                observed.append(case)
                return SummaryGenerationResult(**{flag: True})

            monkeypatch.setattr(ComprehensiveChunkWriter, "process_scope", refuse)

        for name, value in {
            "dispatcher": server.dispatcher,
            "_repo_resolver": resolver,
            "sqlite_store": None,
            "_gate": HandshakeGate(secret=""),
            "_task_registry": registry,
            "_lazy_summarizer": lazy,
        }.items():
            monkeypatch.setattr(stdio_runner, name, value)
        async with _connected(registry=registry, raw_stdio=True) as (wire, _):
            params = {"name": "write_summaries", "arguments": {"repository": str(repo), "limit": 1}}
            ordinary = await wire.request("tools/call", params)
            admission = await wire.request("tools/call", {**params, "task": {}})
            task_id = admission["result"]["task"]["taskId"]
            retrieval = await wire.request("tasks/result", {"taskId": task_id})
            terminal = await wire.request("tasks/get", {"taskId": task_id})

    assert observed == ["sqlite_busy" if case == "sqlite-locked" else case] * 2
    result = retrieval["result"]
    related = result.pop("_meta")["io.modelcontextprotocol/related-task"]["taskId"]
    assert related == task_id
    assert result == ordinary["result"]
    assert result["isError"] is True and terminal["result"]["status"] == "failed"
    payload = result["structuredContent"]
    if case == "sqlite-locked":
        assert payload["error"] == "Tool execution failed: write_summaries"
        assert "database is locked" not in str(result)
    else:
        assert payload["code"] == (
            "writer_busy" if case == "writer-busy" else "rebuild_in_progress"
        )
        assert payload["readiness"]["state"] == "ready"
        assert payload["summaries_committed"] == 0
    record_property(
        "tasks_observation",
        {
            "request_ids": [frame["id"] for frame in (ordinary, admission, retrieval, terminal)],
            "observation_ids": {
                "writer": f"summary-pair-{case}:writer-outcomes",
                "retrieval": f"summary-pair-{case}:tasks-result",
            },
            "writer_outcomes": observed,
            "same_result": True,
            "related_task": True,
            "terminal": terminal["result"]["status"],
            "code": payload.get("code"),
            "committed": payload.get("summaries_committed"),
            "readiness": (payload.get("readiness") or {}).get("state"),
        },
    )


@pytest.mark.asyncio
@pytest.mark.timeout(35)
async def test_ordinary_and_task_attempted_missing_count_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property
) -> None:
    repo, repo_id = build_temp_repo(
        tmp_path, "summary-counter", seed_files={"a.py": "a = 1\n", "b.py": "b = 2\n"}
    )
    registry = MCPTaskRegistry()
    lazy = SimpleNamespace(
        can_summarize=lambda: True,
        _get_model_name=lambda: "fixture-model",
        update_session=lambda _: None,
    )
    attempted = []

    async def fail_one(self, **kwargs) -> None:
        attempted.append([chunk["chunk_id"] for chunk in kwargs["chunks"]])
        raise OSError("disposable file summarizer unavailable")

    monkeypatch.setattr(ComprehensiveChunkWriter, "can_summarize", lambda self: True)
    monkeypatch.setattr(ComprehensiveChunkWriter, "summarize_file_chunks", fail_one)
    with boot_test_server(tmp_path, [repo]) as server:
        db = Path(server.registry.get(repo_id).index_path)
        _seed_chunk(db, "a.py", "first")
        _seed_chunk(db, "b.py", "second")

        def read_rows() -> list[int]:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as reader:
                return list(
                    reader.execute(
                        "SELECT (SELECT COUNT(*) FROM code_chunks), "
                        "(SELECT COUNT(*) FROM chunk_summaries)"
                    ).fetchone()
                )

        before = read_rows()
        for name, value in {
            "dispatcher": server.dispatcher,
            "_repo_resolver": server.repo_resolver,
            "sqlite_store": None,
            "_gate": HandshakeGate(secret=""),
            "_task_registry": registry,
            "_lazy_summarizer": lazy,
        }.items():
            monkeypatch.setattr(stdio_runner, name, value)
        async with _connected(registry=registry, raw_stdio=True) as (wire, _):
            params = {"name": "write_summaries", "arguments": {"repository": str(repo), "limit": 1}}
            ordinary = await wire.request("tools/call", params)
            between = read_rows()
            admission = await wire.request("tools/call", {**params, "task": {}})
            task_id = admission["result"]["task"]["taskId"]
            result = await wire.request("tasks/result", {"taskId": task_id})
            status = await wire.request("tasks/get", {"taskId": task_id})
        after = read_rows()

    ordinary_result = ordinary["result"]
    retrieved_result = result["result"]
    assert retrieved_result["_meta"]["io.modelcontextprotocol/related-task"]["taskId"] == task_id
    assert status["result"]["taskId"] == task_id
    assert status["result"]["status"] == "completed"
    assert before == between == after == [2, 0]
    assert attempted == [["first"], ["first"]]

    def comparable(frame: dict, *, persisted: bool) -> dict:
        assert frame["isError"] is False
        payload = frame["structuredContent"].copy()
        assert json.loads(frame["content"][0]["text"]) == payload
        assert payload.pop("persisted") is persisted
        return payload

    ordinary_payload = comparable(ordinary_result, persisted=True)
    retrieved_payload = comparable(retrieved_result, persisted=False)
    assert (
        ordinary_payload
        == retrieved_payload
        == {
            "chunks_summarized": 0,
            "limit": 1,
            "model_used": None,
            "summary_work": SummaryWork().to_dict(),
            "semantic_vectors_written": False,
            "summary_chunks_attempted": 1,
            "summary_missing_chunks": 1,
        }
    )
    record_property(
        "tasks_observation",
        {
            "request_ids": [frame["id"] for frame in (ordinary, admission, result, status)],
            "observation_ids": {
                "writer": "summary-attempted-missing:file-attempts",
                "reader": "summary-attempted-missing:sqlite-counts",
                "retrieval": "summary-attempted-missing:tasks-result",
            },
            "attempted_work": attempted,
            "row_counts": [before, between, after],
            "ordinary": ordinary_result["structuredContent"],
            "retrieved": retrieved_result["structuredContent"],
            "related_task": True,
            "terminal": status["result"]["status"],
        },
    )


@pytest.mark.asyncio
@pytest.mark.timeout(35)
@pytest.mark.parametrize(
    "order", [("ordinary", "task"), ("task", "ordinary")], ids=["ordinary-first", "task-first"]
)
@pytest.mark.parametrize(
    ("limit", "mixed", "expected_attempts", "expected_keys"),
    [
        (1, False, ["first"], ["first"]),
        (2, False, ["first", "second"], ["first", "second"]),
        (2, True, ["first", "second"], ["first"]),
    ],
    ids=["binding", "nonbinding", "mixed"],
)
async def test_ordinary_and_task_summary_budget_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property,
    order: tuple[str, str],
    limit: int,
    mixed: bool,
    expected_attempts: list[str],
    expected_keys: list[str],
) -> None:
    attempts: list[str] = []

    async def provider(*, file_path, chunks, **kwargs):
        attempts.extend(chunk.chunk_id for chunk in chunks)
        if mixed and Path(file_path).name == "b.py":
            raise OSError("disposable provider failure")
        return SimpleNamespace(
            summaries=[
                SimpleNamespace(chunk_id=chunk.chunk_id, summary="fixture:" + chunk.chunk_id)
                for chunk in chunks
            ]
        )

    async def no_fallback(self, **kwargs):
        return ()

    monkeypatch.setattr(
        task_write_summaries.Settings,
        "get_profile_summarization_config",
        lambda self, _: {},
    )
    monkeypatch.setattr(FileBatchSummarizer, "_recover_with_profile_or_topological", no_fallback)
    monkeypatch.setattr(ComprehensiveChunkWriter, "can_summarize", lambda self: True)
    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    monkeypatch.setattr("baml_sdk.SummarizeFileChunks", provider)
    monkeypatch.setenv("CEREBRAS_API_KEY", "dummy-offline")

    # The offline BAML endpoint represents fixture-model. Bind its attribution
    # to the generated rows before the real transaction and wire reporting.
    batch = FileBatchSummarizer._call_batch_api

    async def fixture_batch(self, *args, **kwargs):
        generated = await batch(self, *args, **kwargs)
        return tuple(replace(item, llm_model="fixture-model") for item in generated)

    monkeypatch.setattr(FileBatchSummarizer, "_call_batch_api", fixture_batch)
    lazy = SimpleNamespace(
        can_summarize=lambda: True,
        _get_model_name=lambda: "fixture-model",
        update_session=lambda _: None,
    )
    observed = {}
    files = {"a.py": "first", "b.py": "second"}
    if mixed:
        files["c.py"] = "third"

    for route in order:
        attempts.clear()
        base = tmp_path / route
        base.mkdir()
        repo, repo_id = build_temp_repo(
            base,
            "summary-budget",
            seed_files={name: f"x = {idx}\n" for idx, name in enumerate(files)},
        )
        registry = MCPTaskRegistry()
        with boot_test_server(base, [repo]) as server:
            db = Path(server.registry.get(repo_id).index_path)
            for name, key in files.items():
                _seed_chunk(db, name, key)

            def read_rows() -> dict[str, str]:
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as reader:
                    return dict(
                        reader.execute("SELECT chunk_hash, summary_text FROM chunk_summaries")
                    )

            before = read_rows()
            assert before == {}
            for name, value in {
                "dispatcher": server.dispatcher,
                "_repo_resolver": server.repo_resolver,
                "sqlite_store": None,
                "_gate": HandshakeGate(secret=""),
                "_task_registry": registry,
                "_lazy_summarizer": lazy,
            }.items():
                monkeypatch.setattr(stdio_runner, name, value)

            params = {
                "name": "write_summaries",
                "arguments": {"repository": str(repo), "limit": limit},
            }
            async with _connected(registry=registry, raw_stdio=True) as (wire, _):
                if route == "task":
                    admission = await wire.request("tools/call", {**params, "task": {}})
                    task_id = admission["result"]["task"]["taskId"]
                    frame = await wire.request("tasks/result", {"taskId": task_id})
                    assert (
                        frame["result"]["_meta"]["io.modelcontextprotocol/related-task"]["taskId"]
                        == task_id
                    )
                    status = await wire.request("tasks/get", {"taskId": task_id})
                    assert status["result"]["taskId"] == task_id
                    assert status["result"]["status"] == "completed"
                    requests = [admission["id"], frame["id"], status["id"]]
                else:
                    frame = await wire.request("tools/call", params)
                    requests = [frame["id"]]
                result = frame["result"]
                assert result["isError"] is False
                payload = result["structuredContent"]
                assert json.loads(result["content"][0]["text"]) == payload

            after = read_rows()
            assert after == {key: f"fixture:{key}" for key in expected_keys}
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as reader:
                assert dict(
                    reader.execute("SELECT chunk_hash, llm_model FROM chunk_summaries")
                ) == {key: "fixture-model" for key in expected_keys}
            assert attempts == expected_attempts
            assert payload == {
                "chunks_summarized": len(after),
                "summary_work": SummaryWork(
                    generation_calls=len(expected_attempts),
                    generation_targets=len(expected_attempts),
                    generated_targets=len(after),
                ).to_dict(),
                "limit": limit,
                "model_used": "fixture-model",
                "persisted": True,
                "semantic_vectors_written": False,
                "summary_chunks_attempted": len(expected_attempts),
                "summary_missing_chunks": len(expected_attempts) - len(after),
            }
            observed[route] = {
                "request_ids": requests,
                "before": before,
                "after": after,
                "payload": payload,
                "attempts": attempts.copy(),
            }

    record_property(
        "tasks_observation",
        {
            "order": list(order),
            "routes": observed,
            "related_task": True,
            "terminal": "completed",
        },
    )
