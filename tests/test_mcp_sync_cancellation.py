"""Record July cancellation through real staged writes and STDIO drain."""

from __future__ import annotations

import hashlib
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from mcp import types
from mcp.server.stdio import stdio_server
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp.shared.message import SessionMessage

from mcp_server.cli import stdio_runner
from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.indexing import summarization
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.store_registry import StoreRegistry
from scripts.installed_runtime_smoke import _ProtocolConnection, environment
from scripts.protocol_receipts import (
    MEASURE_INJECTIONS,
    ReceiptError,
    projection_digest,
    require,
    verify_measure_case,
)
from tests.test_git_index_manager import _get_head_commit, _make_git_repo
from tests.test_mcp2_stdio_wire import MODERN_META


@asynccontextmanager
async def _recorded_stdio():
    inbound, stdin = anyio.create_memory_object_stream[str](0)
    outbound, replies = anyio.create_memory_object_stream[str](0)

    class Input:
        async def send(self, message) -> None:
            await inbound.send(message.message.model_dump_json(by_alias=True) + "\n")

    class Output:
        async def write(self, line: str) -> None:
            await outbound.send(line)

        async def flush(self) -> None:
            pass

    async with inbound, stdin, outbound, replies:
        async with stdio_server(stdin=stdin, stdout=Output()) as streams:
            try:
                yield Recorder(Input(), replies), streams, inbound
            finally:
                await inbound.aclose()
                await streams[1].aclose()


class Recorder:
    def __init__(self, send, receive) -> None:
        self.send = send
        self.receive = receive
        self.frames = []
        self.replies = {}
        self.drained = anyio.Event()

    async def record(self) -> None:
        async for line in self.receive:
            frame = json.loads(line)
            self.frames.append(("out", frame))
            if frame.get("id") in self.replies:
                self.replies[frame["id"]].set()
        self.drained.set()

    async def request(self, request_id: int, method: str, **params) -> None:
        self.replies[request_id] = anyio.Event()
        await self.write(
            types.JSONRPCRequest(
                jsonrpc="2.0",
                id=request_id,
                method=method,
                params={"_meta": MODERN_META, **params},
            )
        )

    async def cancel(self, request_id: int) -> None:
        await self.write(
            types.JSONRPCNotification(
                jsonrpc="2.0",
                method="notifications/cancelled",
                params={"requestId": request_id},
            )
        )

    async def write(self, message) -> None:
        self.frames.append(("in", message.model_dump(mode="json", by_alias=True)))
        await self.send.send(SessionMessage(message))

    async def result(self, request_id: int) -> dict:
        await self.replies[request_id].wait()
        matches = self.responses(request_id)
        assert len(matches) == 1
        result = matches[0]["result"]
        assert not result.get("isError")
        return result

    def responses(self, request_id: int) -> list[dict]:
        return [
            frame
            for direction, frame in self.frames
            if direction == "out" and frame.get("id") == request_id
        ]


async def _serve(streams, stopped: anyio.Event) -> None:
    server = stdio_runner._build_server()
    read, write = streams
    async with read, write:
        await server.run(read, write, stdio_runner._initialization_options(server))
    stopped.set()


def _watch_cancel(monkeypatch, target: int) -> tuple[anyio.Event, dict]:
    receive_cancel = JSONRPCDispatcher._dispatch_notification
    seen, ingresses = anyio.Event(), {}

    def observe_notification(dispatcher, message, *args):
        receive_cancel(dispatcher, message, *args)
        if message.method == "notifications/cancelled":
            request_id = message.params["requestId"]
            flight = dispatcher._in_flight.get(request_id)
            ingresses[request_id] = flight is not None and flight.dctx.cancel_requested.is_set()
            if request_id == target:
                seen.set()

    monkeypatch.setattr(JSONRPCDispatcher, "_dispatch_notification", observe_notification)
    return seen, ingresses


@pytest.fixture
def repository(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
    monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS", raising=False)
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = _make_git_repo(tmp_path)
    (repo / ".git/info/exclude").write_text("/.mcp-index/\n")
    (repo / "nested").mkdir()
    paths = [repo / "nested" / name for name in ("alpha.md", "beta.md", "gamma.md")]
    for path in paths:
        path.write_text(f"# Baseline {path.stem}\n\nBaseline material.\n")
    _commit(repo, "baseline fixture")
    monkeypatch.setenv("MCP_INDEX_STORAGE_PATH", str(tmp_path / "indexes"))
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    registry = RepositoryRegistry(tmp_path / "registry.json")
    repo_id = registry.register_repository(str(repo))
    stores = StoreRegistry.for_registry(registry)
    dispatcher = EnhancedDispatcher(
        plugins=[],
        use_plugin_factory=False,
        enable_advanced_features=False,
        semantic_search_enabled=False,
        memory_aware=False,
        multi_repo_enabled=False,
    )
    resolver = RepoResolver(registry, stores)
    manager = GitAwareIndexManager(registry, dispatcher, resolver, stores)
    monkeypatch.setattr(stdio_runner, "_repo_resolver", resolver)
    monkeypatch.setattr(stdio_runner, "_git_index_manager", manager)
    monkeypatch.setattr(stdio_runner, "dispatcher", dispatcher)
    monkeypatch.setattr(stdio_runner, "_lazy_summarizer", None)
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    try:
        yield repo, paths, registry, repo_id, manager, resolver
    finally:
        dispatcher.shutdown()
        stores.shutdown()


def _probe(repo: Path, repo_id: str, expected: str) -> int:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
import sys
from pathlib import Path
from mcp_server.indexing.lock_registry import IndexingLockRegistry
try:
    with IndexingLockRegistry().acquire(sys.argv[1], repo_path=Path(sys.argv[2]), timeout=0.2):
        outcome = 'acquired'
except TimeoutError:
    outcome = 'blocked'
print(os.getpid(), outcome)
""",
            repo_id,
            str(repo),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    pid, outcome = result.stdout.split()
    assert outcome == expected
    assert int(pid) != os.getpid()
    return int(pid)


def _commit(repo: Path, message: str) -> None:
    for args in (("add", "--all"), ("commit", "-m", message)):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _markers(path: Path, hashes: set[str]) -> dict:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
        rows = reader.execute(
            "SELECT f.relative_path, x.content FROM files f JOIN fts_code x "
            "ON CAST(x.file_id AS TEXT) = CAST(f.id AS TEXT) ORDER BY f.relative_path"
        ).fetchall()
    matched = [(name, hashlib.sha256(content.encode()).hexdigest()) for name, content in rows]
    matched = [row for row in matched if row[1] in hashes]
    return {
        "count": len(matched),
        "digest": projection_digest(matched),
    }


async def _exercise(repository, monkeypatch, timing: str, cancelled: bool, scoped: bool) -> dict:
    repo, paths, registry, repo_id, manager, resolver = repository
    target = str(repo / "nested") if scoped else registry.get(repo_id).name
    old_hashes = {hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    for path in paths:
        path.write_text(f"# Updated {path.stem}\n\nChanged fixture material.\n")
    _commit(repo, "changed fixture")
    if scoped:
        # Start with a ready registration whose selected snapshot contains old
        # file rows, so nested reindex has committed-tree work to repair.
        registry.update_indexed_commit(repo_id, _get_head_commit(repo), branch="main")
    hashes = {hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    active, release, settled = threading.Event(), threading.Event(), threading.Event()
    stages = []
    commits = []
    publishes = []
    cancel_seen, ingresses = _watch_cancel(monkeypatch, 10)

    def pause() -> None:
        active.set()
        assert release.wait(20)

    dispatch_file = manager.dispatcher._index_file_with_lexical_timeout
    clear_rows = manager.dispatcher._clear_file_index_rows
    rebuild = manager._rebuild_repository_index_locked
    checkpoint = manager._rebuild_checkpoint
    publish = registry.publish_generation

    def observe_file(ctx, path, *args, **kwargs):
        marked = path.relative_to(ctx.workspace_root).as_posix() in relative_paths
        if marked:
            stages[:] = [Path(ctx.sqlite_store.db_path)]
        result = dispatch_file(ctx, path, *args, **kwargs)
        if marked and result.status.value == "indexed":
            commits.append(path)
            if timing == "committed_stage" and len(commits) == 1:
                pause()
        return result

    def observe_transaction(store, file_id, conn=None, **kwargs):
        result = clear_rows(store, file_id, conn, **kwargs)
        if (
            timing == "first_transaction"
            and not active.is_set()
            and stages
            and Path(store.db_path) == stages[0]
            and conn is not None
        ):
            row = conn.execute("SELECT content_hash FROM files WHERE id=?", (file_id,)).fetchone()
            if row is not None and row[0] in hashes:
                assert conn.in_transaction
                pause()
        return result

    def observe_rebuild(*args, **kwargs):
        assert bool(kwargs.get("stage_operation")) is scoped
        try:
            return rebuild(*args, **kwargs)
        finally:
            settled.set()

    def observe_checkpoint(name):
        checkpoint(name)
        if timing == name == "before_publish":
            pause()

    def observe_publish(*args, **kwargs):
        result = publish(*args, **kwargs)
        publishes.append(kwargs["generation"])
        if timing == "after_publish":
            pause()
        return result

    monkeypatch.setattr(manager.dispatcher, "_index_file_with_lexical_timeout", observe_file)
    monkeypatch.setattr(manager.dispatcher, "_clear_file_index_rows", observe_transaction)
    monkeypatch.setattr(manager, "_rebuild_repository_index_locked", observe_rebuild)
    monkeypatch.setattr(manager, "_rebuild_checkpoint", observe_checkpoint)
    monkeypatch.setattr(registry, "publish_generation", observe_publish)

    def snapshot() -> dict:
        current = RepositoryRegistry(registry.registry_path).get(repo_id)
        stage = stages[0] if stages else None
        return {
            "generation": current.index_generation,
            "registration": current.registration_id,
            "readiness": resolver.classify(repo).state.value,
            "reader": uuid.uuid4().hex,
            "selected": _markers(current.index_path, hashes),
            "selected_baseline": _markers(current.index_path, old_hashes),
            "stage": _markers(stage, hashes) if stage is not None and stage.exists() else None,
            "stage_generation": stage.stem if stage is not None else None,
            "promoted": stage == current.index_path,
        }

    relative_paths = {path.relative_to(repo).as_posix() for path in paths}
    before = snapshot()
    token = "fixture-reindex" if scoped else 0
    stopped = anyio.Event()

    with anyio.fail_after(45):
        async with anyio.create_task_group() as group:
            async with _recorded_stdio() as (wire, streams, inbound):
                group.start_soon(_serve, streams, stopped)
                group.start_soon(wire.record)
                await wire.request(1, "server/discover")
                assert "2026-07-28" in (await wire.result(1))["supportedVersions"]
                arguments = {"path": target} if scoped else {"repository": target}
                await wire.request(
                    10,
                    "tools/call",
                    name="reindex",
                    arguments=arguments,
                    _meta={**MODERN_META, "progressToken": token},
                )
                try:
                    assert await anyio.to_thread.run_sync(active.wait, 15)
                    await wire.cancel(99)
                    await wire.request(11, "tools/list")
                    assert "reindex" in {tool["name"] for tool in (await wire.result(11))["tools"]}
                    if cancelled:
                        await wire.cancel(10)
                        await cancel_seen.wait()
                        assert ingresses[10]
                    assert not settled.is_set()
                    during = snapshot()
                    blocked = await anyio.to_thread.run_sync(_probe, repo, repo_id, "blocked")
                finally:
                    release.set()
                assert await anyio.to_thread.run_sync(settled.wait, 15)
                acquired = await anyio.to_thread.run_sync(_probe, repo, repo_id, "acquired")
                after = snapshot()
                if not cancelled:
                    await wire.result(10)
                    await wire.cancel(10)
                    await cancel_seen.wait()
                    assert not ingresses[10]
                await wire.request(12, "tools/list")
                await wire.result(12)
                await wire.cancel(11)
                await wire.request(13, "tools/list")
                await wire.result(13)
                assert not ingresses[99] and not ingresses[11]
                await inbound.aclose()
                await stopped.wait()
            await wire.drained.wait()

    assert len(wire.responses(10)) == int(not cancelled)
    assert not any(
        frame.get("method") == "notifications/progress"
        for direction, frame in wire.frames
        if direction == "out"
    )
    assert before["selected"]["count"] == 0
    assert (
        during["stage"]["count"]
        == {
            "first_transaction": 0,
            "committed_stage": 1,
            "before_publish": len(paths),
            "after_publish": len(paths),
        }[timing]
    )
    assert during["promoted"] is (timing == "after_publish")
    assert during["selected"]["count"] == (len(paths) if during["promoted"] else 0)
    assert during["generation"] == (publishes[0] if during["promoted"] else before["generation"])
    assert after["promoted"] and after["selected"] == after["stage"]
    assert after["selected"]["count"] == len(paths)
    assert after["generation"] == publishes[0] != before["generation"]
    assert len(commits) == len(paths) and len(publishes) == 1
    unrelated = (1, 11, 12, 13)
    observation = {
        "kind": "instrumented_writer",
        "injections": MEASURE_INJECTIONS["scoped" if scoped else "staged"],
        "baseline": before,
        "barrier": during,
        "drain": after,
        "writer_pid": os.getpid(),
        "blocked_pid": blocked,
        "acquired_pid": acquired,
        "file_commits": len(commits),
        "publications": publishes,
        **_wire_observation(wire, 10, token, cancelled, unrelated),
    }
    if cancelled:
        for frame, failure in (
            (
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 10},
                },
                "measure_related_notification",
            ),
            (wire.responses(11)[0], "measure_response_multiplicity"),
        ):
            wire.frames.append(("out", frame))
            try:
                with pytest.raises(ReceiptError, match=failure):
                    _wire_observation(wire, 10, token, cancelled, unrelated)
            finally:
                wire.frames.pop()
    if timing == "before_publish":
        broken_stage = {**during["stage"], "digest": projection_digest([])}
        node = (
            "tests/test_mcp_sync_cancellation.py::test_staged_reindex_cancellation"
            f"[before_publish-{'cancel' if cancelled else 'control'}]"
        )
        with pytest.raises(ReceiptError, match="measure_stage_identity"):
            verify_measure_case(node, {**observation, "barrier": {**during, "stage": broken_stage}})
    return observation


def _wire_observation(
    wire: Recorder, target: int, token: str | int, cancelled: bool, unrelated: tuple[int, ...]
) -> dict:
    # Link allowlisted wire coordinates only. Raw arguments, results and token
    # values never leave the full-duplex recorder.
    requests = [
        frame for direction, frame in wire.frames if direction == "in" and frame.get("id") == target
    ]
    assert len(requests) == 1
    meta = requests[0]["params"]["_meta"]
    issued = meta["progressToken"]
    assert type(issued) is type(token) and issued == token and issued != target
    assert meta["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
    correlated = [
        frame
        for direction, frame in wire.frames
        if direction == "in"
        and frame.get("method") == "notifications/cancelled"
        and frame["params"]["requestId"] == target
    ]
    assert len(correlated) == 1
    assert wire.drained.is_set()
    expected = {request: 1 for request in unrelated}
    expected[target] = int(not cancelled)
    assert set(expected) == set(wire.replies)
    counts = dict.fromkeys(expected, 0)
    for direction, frame in wire.frames:
        if direction != "out":
            continue
        if "method" in frame:
            params = frame.get("params", {})
            require(
                params.get("requestId") != target and params.get("progressToken") != token,
                "measure_related_notification",
            )
            raise ReceiptError("measure_unexpected_outbound_method")
        request = frame.get("id")
        assert type(request) is int and request in counts, "unexpected outbound response"
        assert frame.get("jsonrpc") == "2.0" and "result" in frame and "error" not in frame
        counts[request] += 1
    require(counts == expected, "measure_response_multiplicity")
    return {
        "request_id": target,
        "active_cancel": cancelled,
        "drained": wire.drained.is_set(),
        "token_kind": type(issued).__name__,
        "token_zero": type(issued) is int and issued == 0,
        "target_responses": counts[target],
        "unrelated_responses": [counts[request] for request in unrelated],
        "related_notifications": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [True, False], ids=["cancel", "control"])
@pytest.mark.parametrize("timing", ["first_transaction", "committed_stage"])
async def test_scoped_reindex_cancellation(
    repository, monkeypatch, timing, cancelled, record_property
):
    record_property(
        "measure_observation", await _exercise(repository, monkeypatch, timing, cancelled, True)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [True, False], ids=["cancel", "control"])
@pytest.mark.parametrize("timing", ["first_transaction", "before_publish", "after_publish"])
async def test_staged_reindex_cancellation(
    repository, monkeypatch, timing, cancelled, record_property
):
    record_property(
        "measure_observation", await _exercise(repository, monkeypatch, timing, cancelled, False)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [True, False], ids=["cancel", "control"])
@pytest.mark.parametrize("timing", ["provider_pending", "provider_returned"])
async def test_summary_batch_cancellation(
    repository, monkeypatch, timing, cancelled, record_property
):
    repo, paths, registry, repo_id, _, resolver = repository
    ctx = resolver.resolve_ready(repo)
    store = ctx.sqlite_store
    config = {"profile_id": "fixture", "base_url": "http://localhost", "model_name": "fixture"}
    writer_class = summarization.ComprehensiveChunkWriter
    init = writer_class.__init__
    process_scope = writer_class.process_scope
    summarize = writer_class.summarize_file_chunks
    await_call = writer_class._await_summary_call_with_timeout
    write_fence = resolver.write_fence
    writers = []
    batch_hashes = []
    preexisting = "measure-preexisting"
    active, release, settled, stopped = (anyio.Event() for _ in range(4))
    cancel_seen, ingresses = _watch_cancel(monkeypatch, 10)
    fences = []

    def initialize(writer, *args, **kwargs):
        init(writer, *args, **{**kwargs, "summarization_config": config})
        writer._sqlite_store = store
        writers.append(writer)

    async def provider(writer, file_id, file_path, content, chunks, symbols, **kwargs):
        hashes = {chunk["chunk_id"] for chunk in chunks}
        assert len(hashes) >= 2
        assert preexisting not in hashes
        batch_hashes.append(hashes)
        if timing == "provider_pending" and len(batch_hashes) == 2:
            active.set()
            await release.wait()
        return [
            summarization.GeneratedSummary(item, "Fixture provider result")
            for item in sorted(hashes)
        ]

    async def observe_return(writer, call, **kwargs):
        result = await await_call(writer, call, **kwargs)
        if timing == "provider_returned" and len(batch_hashes) == 2:
            assert len(result) >= 2
            active.set()
            await release.wait()
        return result

    async def observe_scope(writer, *args, **kwargs):
        try:
            return await process_scope(writer, *args, **kwargs)
        finally:
            settled.set()

    async def with_timeout(writer, **kwargs):
        return await summarize(writer, **{**kwargs, "call_timeout_seconds": 15})

    def observe_fence(context):
        gate = write_fence(context)

        @contextmanager
        def fence():
            with gate() as decision:
                earlier_rows = stored_rows()
                yield decision
                # The writer also enters this fence before each send. Only a
                # fence that covered a commit is evidence, attributed to the
                # rows committed under it while the lock is still held.
                if committed := stored_rows() - earlier_rows:
                    assert decision
                    fences.append(
                        {
                            "pid": _probe(repo, repo_id, "blocked"),
                            "batch_digest": projection_digest([fingerprint, sorted(committed)]),
                        }
                    )

        return fence

    # Seed inputs only. All request-owned summary rows must come from the
    # deterministic provider and the production batch transaction.
    repo_row = store.ensure_repository_row(repo)
    fingerprint = writer_class(
        db_path=store.db_path,
        qdrant_client=None,
        summarization_config=config,
    )._prompt_fingerprint()
    for index, path in enumerate(paths[:2]):
        file_id = store.store_file(repo_row, path=path, language="markdown")
        for slot in range(3):
            chunk_id = preexisting if index == slot == 0 else f"measure-input-{index}-{slot}"
            store.store_chunk(
                file_id=file_id,
                content="Synthetic chunk input.",
                content_start=0,
                content_end=21,
                line_start=slot + 1,
                line_end=slot + 1,
                chunk_id=chunk_id,
                chunk_type="code",
                node_id=chunk_id,
                treesitter_file_id=f"fixture-{index}",
            )
        if index == 0:
            store.store_chunk_summary(
                preexisting,
                file_id,
                1,
                1,
                "Preexisting fixture",
                "fixture",
                profile_id="fixture",
                prompt_fingerprint=fingerprint,
                is_authoritative=True,
            )

    monkeypatch.setattr(
        stdio_runner,
        "_lazy_summarizer",
        SimpleNamespace(
            can_summarize=lambda: True,
            _get_model_name=lambda: "fixture",
            update_session=lambda _: None,
        ),
    )
    monkeypatch.setattr(writer_class, "__init__", initialize)
    monkeypatch.setattr(writer_class, "can_summarize", lambda _: True)
    monkeypatch.setattr(writer_class, "_get_model_name", lambda *args, **kwargs: "fixture")
    monkeypatch.setattr(writer_class, "_call_profile_batch_api", provider)
    monkeypatch.setattr(writer_class, "_await_summary_call_with_timeout", observe_return)
    monkeypatch.setattr(writer_class, "process_scope", observe_scope)
    monkeypatch.setattr(writer_class, "summarize_file_chunks", with_timeout)
    monkeypatch.setattr(summarization, "learned_models_allowed", lambda: True)
    monkeypatch.setattr(resolver, "write_fence", observe_fence)

    readers = []

    def summary_rows() -> set[str]:
        readers.append(uuid.uuid4().hex)
        return stored_rows()

    def stored_rows() -> set[str]:
        with closing(
            sqlite3.connect(Path(store.db_path).as_uri() + "?mode=ro", uri=True)
        ) as reader:
            return {
                row[0]
                for row in reader.execute(
                    "SELECT chunk_hash FROM chunk_summaries WHERE profile_id = ? "
                    "AND prompt_fingerprint = ? AND is_authoritative = 1",
                    ("fixture", fingerprint),
                )
            }

    baseline = summary_rows()
    assert baseline == {preexisting}
    with anyio.fail_after(35):
        async with anyio.create_task_group() as group:
            async with _recorded_stdio() as (wire, streams, inbound):
                group.start_soon(_serve, streams, stopped)
                group.start_soon(wire.record)
                await wire.request(1, "server/discover")
                await wire.result(1)
                await wire.request(
                    10,
                    "tools/call",
                    name="write_summaries",
                    arguments={"repository": registry.get(repo_id).name, "limit": 10},
                    _meta={**MODERN_META, "progressToken": "fixture-summary"},
                )
                await active.wait()
                assert not settled.is_set()
                await wire.request(11, "tools/list")
                await wire.result(11)
                provider_pid = await anyio.to_thread.run_sync(_probe, repo, repo_id, "acquired")
                if cancelled:
                    await wire.cancel(10)
                    await cancel_seen.wait()
                    assert ingresses[10]
                during = summary_rows()
                release.set()
                await settled.wait()
                acquired_pid = await anyio.to_thread.run_sync(_probe, repo, repo_id, "acquired")
                await wire.request(12, "tools/list")
                await wire.result(12)
                if not cancelled:
                    await wire.result(10)
                    await wire.cancel(10)
                    await cancel_seen.wait()
                    assert not ingresses[10]
                await inbound.aclose()
                await stopped.wait()
            await wire.drained.wait()

    after = summary_rows()
    earlier, target = batch_hashes[:2]
    assert earlier.isdisjoint(target)
    assert during == baseline | earlier
    assert after in (during, during | target)
    assert cancelled or after == during | target
    assert fences and len(writers) == 1
    assert len(wire.responses(10)) == int(not cancelled)
    assert not any(
        frame.get("method") == "notifications/progress"
        for direction, frame in wire.frames
        if direction == "out"
    )
    observation = {
        "kind": "instrumented_writer",
        "injections": MEASURE_INJECTIONS["summary"],
        "fixture_rows": len(baseline),
        "earlier_rows": len(earlier),
        "target_rows": len(target),
        "target_at_barrier": len(during & target),
        "target_at_drain": len(after & target),
        "earlier_at_drain": len(after & earlier),
        "writer_pid": os.getpid(),
        "fences": fences,
        "provider_pid": provider_pid,
        "batch_digests": [
            projection_digest([fingerprint, sorted(batch)]) for batch in (baseline, earlier, target)
        ],
        "reader_ids": readers,
        "acquired_pid": acquired_pid,
        **_wire_observation(wire, 10, "fixture-summary", cancelled, (1, 11, 12)),
    }
    node = (
        "tests/test_mcp_sync_cancellation.py::test_summary_batch_cancellation"
        f"[{timing}-{'cancel' if cancelled else 'control'}]"
    )
    # Every stored batch needs its own fence, probed from another process. The
    # writer swallows a failed probe, so count them here.
    verify_measure_case(node, observation)
    if not cancelled:
        with pytest.raises(ReceiptError, match="measure_fence_batch"):
            verify_measure_case(node, {**observation, "fences": fences[:1]})
    record_property("measure_observation", observation)


@pytest.mark.asyncio
async def test_july_cancel_session(repository, tmp_path, record_property):
    """Replay the packaged entrypoint separately from instrumented writer cases."""
    install = os.getenv("MCP_PROTOCOL_INSTALL_ROOT")
    if install is None:
        pytest.skip("requires the retained WIRE install")
    repo, _, registry, repo_id, _, _ = repository
    packaged = tmp_path / "packaged"
    packaged.mkdir(mode=0o700)
    sink = packaged / "mcp_server.log"
    # Match the retained WIRE entrypoint probe's startup diagnostic sink.
    sink.symlink_to(os.devnull)
    env = environment(packaged)
    env.update(
        {
            "MCP_REPO_REGISTRY": str(registry.registry_path),
            "MCP_ALLOWED_ROOTS": str(repo),
            "PYTHON_DOTENV_DISABLED": "1",
            "MCP_MAX_PLUGIN_WORKERS": "2",
            "MCP_MAX_MEMORY_MB": "512",
        }
    )
    child = await asyncio.create_subprocess_exec(
        str(Path(install) / "venv/bin/index-it-mcp"),
        "stdio",
        cwd=packaged,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        connection = _ProtocolConnection(child, modern=True)
        discovery, _ = await connection.request("server/discover", {})
        assert discovery["supportedVersions"] == ["2026-07-28"]
        catalog, _ = await connection.request("tools/list", {})
        assert {"write_summaries", "get_status"} <= {tool["name"] for tool in catalog["tools"]}
        await connection.call("get_status", {}, "success")
        summary, _ = await connection.request(
            "tools/call",
            {"name": "write_summaries", "arguments": {"repository": registry.get(repo_id).name}},
        )
        assert summary["resultType"] == "complete"
        assert summary["structuredContent"]["error"] == "Summarization not available"
        for request_id in (999, connection.frames[-1]["sent"]):
            child.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": request_id},
                    }
                ).encode()
                + b"\n"
            )
        await child.stdin.drain()
        await connection.call("get_status", {}, "success")
        child.stdin.close()
        assert not await asyncio.wait_for(child.stdout.read(), timeout=15)
        assert await asyncio.wait_for(child.wait(), timeout=15) == 0
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        assert sink.is_symlink() and sink.readlink() == Path(os.devnull)
        sink.unlink()
    record_property(
        "measure_observation",
        {
            "kind": "retained_entrypoint",
            "injections": [],
            "protocol": "2026-07-28",
            "summary_reachability": "provider_unavailable",
            "exit_status": child.returncode,
        },
    )
