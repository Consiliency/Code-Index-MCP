"""Source controls for the output schemas emitted by the locked SDK."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from mcp_server.cli import stdio_runner
from mcp_server.indexing.summarization import FileBatchSummarizer
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo
from tests.test_mcp2_stdio_wire import MODERN_META, _connected

CATALOG = (
    "symbol_lookup",
    "search_code",
    "get_status",
    "list_plugins",
    "reindex",
    "write_summaries",
    "summarize_sample",
    "handshake",
)


def assert_single_match(schema: dict, payload: dict) -> None:
    Draft202012Validator(schema).validate(payload)
    assert sum(Draft202012Validator(branch).is_valid(payload) for branch in schema["oneOf"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2024-11-05", "2025-03-26"])
async def test_legacy_serialization_preserves_lexical_list_and_status_object(
    tmp_path, monkeypatch, era
):
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("MCP_INDEX_STORAGE_PATH", str(tmp_path / "indexes"))
    repo, _ = build_temp_repo(
        tmp_path,
        "fixture",
        seed_files={"target.py": "def receipt_fixture_lookup():\n    return 42\n"},
    )
    with boot_test_server(tmp_path, [repo]) as backend:
        monkeypatch.setattr(stdio_runner, "_gate", None)
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        async with _connected(era, raw_stdio=True) as (wire, init):
            assert init["protocolVersion"] == era
            tools = (await wire.result("tools/list"))["tools"]
            schemas = {tool["name"]: tool.get("outputSchema") for tool in tools}
            search = await wire.result(
                "tools/call",
                {
                    "name": "search_code",
                    "arguments": {"query": "receipt_fixture_lookup", "repository": str(repo)},
                },
            )
            hits = json.loads(search["content"][0]["text"])
            assert search["isError"] is False
            assert isinstance(hits, list)
            assert [Path(hit["file"]).name for hit in hits] == ["target.py"]
            assert hits[0]["line"] == 1
            status = await wire.result("tools/call", {"name": "get_status", "arguments": {}})
            body = json.loads(status["content"][0]["text"])
            assert status["isError"] is False
            assert body["version"] == init["serverInfo"]["version"]
            assert len(body["repositories"]) == 1
            assert body["repositories"][0]["readiness"] == "ready"
            # The locked SDK emits the extension field on both legacy revisions.
            assert search["structuredContent"] == {"results": hits}
            assert status["structuredContent"] == body
            assert_single_match(schemas["search_code"], search["structuredContent"])
            assert_single_match(schemas["get_status"], body)


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_source_catalog_and_sanitization(monkeypatch, era):
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    service_calls = []

    def service_failure(**kwargs):
        service_calls.append(kwargs["options"].query)
        raise RuntimeError("private-provider-error")

    monkeypatch.setattr(stdio_runner.tool_handlers, "execute_search_service", service_failure)
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
        if discovery:
            discovered = await wire.result("server/discover", metadata)
            assert era in discovered["supportedVersions"]
        else:
            assert init["protocolVersion"] == era
        tools = (await wire.result("tools/list", metadata))["tools"]
        assert tuple(tool["name"] for tool in tools) == CATALOG
        for tool in tools:
            Draft202012Validator.check_schema(tool["outputSchema"])
        schema = tools[1]["outputSchema"]
        for arguments, expected in [
            ({"query": "private-query"}, "Search failed"),
            (
                {"query": "fixture", "friction_categories": ["private-category"]},
                "Invalid friction categories",
            ),
            ({"query": "   "}, "Invalid query"),
        ]:
            reply = await wire.result(
                "tools/call", {**metadata, "name": "search_code", "arguments": arguments}
            )
            assert reply["isError"] is True
            payload = json.loads(reply["content"][0]["text"])
            assert payload["error"] == expected
            assert payload["details"]
            assert "private-" not in json.dumps(reply)
            assert_single_match(schema, payload)
            if "structuredContent" in reply:
                assert reply["structuredContent"] == payload
        assert service_calls == ["private-query"]

        for code in ("semantic_not_ready", "semantic_search_failed"):
            monkeypatch.setattr(
                stdio_runner.tool_handlers,
                "execute_search_service",
                lambda **kwargs: SimpleNamespace(
                    results=[],
                    semantic_requested=True,
                    source_type=None,
                    friction_categories=[],
                    history_labels=[],
                    history_repos=[],
                    include_source_metadata=False,
                    readiness=None,
                    semantic_readiness=None,
                    index_unavailable=None,
                    code=code,
                    semantic_profile_id="fixture",
                    semantic_collection_name="fixture",
                    message="Semantic results unavailable",
                ),
            )
            reply = await wire.result(
                "tools/call",
                {
                    **metadata,
                    "name": "search_code",
                    "arguments": {"query": "fixture", "semantic": True},
                },
            )
            assert reply["isError"] is True
            payload = json.loads(reply["content"][0]["text"])
            assert payload["code"] == code
            assert payload["results"] == []
            assert_single_match(schema, payload)
            for malformed in (
                {**payload, "results": [{"file": "fixture.py"}]},
                {"results": [], "code": code},
                {**payload, "unexpected": True},
                {},
            ):
                assert not Draft202012Validator(schema).is_valid(malformed)
        assert_single_match(schema, {"results": [{"file": "fixture.py"}]})
        assert_single_match(schema, {"results": [{"file": "fixture.py"}], "code": "ok"})


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_shared_dispatch_outcomes_match_listed_schemas(monkeypatch, era):
    monkeypatch.setenv("MCP_CLIENT_SECRET", "disposable-test-secret")
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}

    async def observe(wire, tool, arguments, error):
        reply = await wire.result(
            "tools/call", {**metadata, "name": tool["name"], "arguments": arguments}
        )
        assert reply["isError"] is bool(error)
        payload = json.loads(reply["content"][0]["text"])
        assert payload.get("error") == error
        assert reply["structuredContent"] == payload
        assert "private-" not in json.dumps(reply)
        assert_single_match(tool["outputSchema"], payload)

    async def fail(**kwargs):
        raise RuntimeError("private-dispatch-error")

    async def empty(**kwargs):
        return []

    async with _connected(None if discovery else era, raw_stdio=True) as (wire, _):
        if discovery:
            await wire.result("server/discover", metadata)
        tools = (await wire.result("tools/list", metadata))["tools"]
        protected = tools[:-1]
        arguments = {"symbol_lookup": {"symbol": "fixture"}, "search_code": {"query": "fixture"}}
        for tool in protected:
            reply = await wire.result(
                "tools/call", {**metadata, "name": tool["name"], "arguments": {}}
            )
            payload = reply["structuredContent"]
            assert reply["isError"] is True
            assert payload["code"] == "handshake_required"
            assert_single_match(tool["outputSchema"], payload)
        await observe(wire, tools[-1], {"secret": "disposable-test-secret"}, None)
        monkeypatch.setattr(stdio_runner, "initialization_error", "private-init-error")
        for tool in protected:
            await observe(
                wire, tool, arguments.get(tool["name"], {}), "MCP server initialization failed"
            )
        monkeypatch.setattr(stdio_runner, "initialization_error", None)
        for tool in protected:
            name = tool["name"]
            handler = f"handle_{name}"
            with monkeypatch.context() as injection:
                injection.setattr(stdio_runner.tool_handlers, handler, fail)
                await observe(wire, tool, arguments.get(name, {}), f"Tool execution failed: {name}")
                injection.setattr(stdio_runner.tool_handlers, handler, empty)
                await observe(wire, tool, arguments.get(name, {}), "No response generated")


@pytest.mark.asyncio
async def test_search_timeout_sanitizes_after_service_entry(monkeypatch):
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    wait_for = asyncio.wait_for

    def blocked_search(**kwargs):
        entered.set()
        try:
            release.wait(timeout=5)
        finally:
            finished.set()

    async def short_search_deadline(future, timeout):
        if timeout != 10.0:
            return await wait_for(future, timeout)
        assert await asyncio.to_thread(entered.wait, 2)
        return await wait_for(future, 0.01)

    monkeypatch.setattr(stdio_runner.tool_handlers, "execute_search_service", blocked_search)
    monkeypatch.setattr(stdio_runner.tool_handlers.asyncio, "wait_for", short_search_deadline)
    try:
        async with _connected(raw_stdio=True) as (wire, _):
            tools = (await wire.result("tools/list"))["tools"]
            reply = await wire.result(
                "tools/call", {"name": "search_code", "arguments": {"query": "private-query"}}
            )
            payload = json.loads(reply["content"][0]["text"])
            assert payload["error"] == "Search timeout"
            assert reply["isError"] is True
            assert reply["structuredContent"] == payload
            assert "private-query" not in json.dumps(reply)
            assert_single_match(tools[1]["outputSchema"], payload)
    finally:
        release.set()
        if entered.is_set():
            assert await asyncio.to_thread(finished.wait, 2)


@pytest.mark.asyncio
async def test_sample_sanitizes_an_individual_failure_in_a_mixed_result(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    monkeypatch.setattr(
        stdio_runner,
        "_lazy_summarizer",
        SimpleNamespace(
            can_summarize=lambda: True,
            _get_model_name=lambda: "fixture",
            update_session=lambda session: None,
        ),
    )
    store = SQLiteStore(tmp_path / "index.db")
    monkeypatch.setattr(stdio_runner, "sqlite_store", store)
    calls = []

    async def summarize(self, *, file_path, **kwargs):
        name = Path(file_path).name
        calls.append(name)
        if name == "failing.py":
            raise RuntimeError("private-provider-error /private/provider-path private-secret")
        return SimpleNamespace(
            summaries=[],
            summaries_written=0,
            chunks_attempted=0,
            authoritative_chunks=0,
            missing_chunk_ids=[],
            remaining_chunks=0,
            scope_drained=True,
            blocked_call_reason=None,
        )

    monkeypatch.setattr(FileBatchSummarizer, "summarize_file_chunks", summarize)
    try:
        repo_id = store.ensure_repository_row(tmp_path)
        paths = [tmp_path / "failing.py", tmp_path / "working.py"]
        for path in paths:
            path.write_text("pass\n", encoding="utf-8")
            store.store_file(repo_id, path=path, relative_path=path.name, language="python")
        async with _connected(raw_stdio=True) as (wire, _):
            tools = (await wire.result("tools/list"))["tools"]
            result = await wire.result(
                "tools/call",
                {"name": "summarize_sample", "arguments": {"paths": [str(path) for path in paths]}},
            )
            payload = json.loads(result["content"][0]["text"])
            rows = {Path(row["file_path"]).name: row for row in payload["files"]}
            assert sorted(calls) == ["failing.py", "working.py"]
            assert rows["failing.py"]["error"] == "Could not summarize file"
            assert rows["working.py"]["summaries"] == []
            assert result["isError"] is False
            assert payload == result["structuredContent"]
            for marker in ("private-provider-error", "/private/provider-path", "private-secret"):
                assert marker not in json.dumps(result)
            schema = tools[6]["outputSchema"]
            assert_single_match(schema, payload)
            malformed = {
                **payload,
                "files": [{**rows["working.py"], "error": "Could not summarize file"}],
            }
            assert not Draft202012Validator(schema).is_valid(malformed)
    finally:
        store.close()
