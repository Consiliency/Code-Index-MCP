"""Correlated raw task retrieval through the pinned SDK writer."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
import jsonschema
import mcp.types as types
import pytest
from mcp.shared.exceptions import MCPError
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from pydantic import TypeAdapter

from mcp_server.cli import stdio_runner
from mcp_server.cli.handshake import HandshakeGate
from mcp_server.cli.task_runtime import RELATED_TASK_METADATA_KEY, SafeTaskProtocolError
from mcp_server.storage.mcp_task_registry import MCPTaskRegistry
from tests.test_mcp2_stdio_wire import HANDSHAKE_VERSIONS, _connected

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(20)]
SCHEMA = Path(__file__).parent / "fixtures/mcp/2025-11-25.schema.json"
SECRET = "disposable-task-fixture-key"
EXPLICIT_NULL = object()
ERROR_DATA = (
    pytest.param({"fixture": [1, False]}, id="object"),
    pytest.param([1, False], id="array"),
    pytest.param(False, id="false"),
    pytest.param(0, id="zero"),
    pytest.param("fixture", id="string"),
    pytest.param(None, id="absent"),
    pytest.param(EXPLICIT_NULL, id="explicit-null"),
)


def assert_rpc_error(frame: dict, request_id: int, error: dict) -> None:
    assert json.dumps(frame, sort_keys=True) == json.dumps(
        {"jsonrpc": "2.0", "id": request_id, "error": error}, sort_keys=True
    )
    raw_schema = SCHEMA.read_bytes()
    assert hashlib.sha256(raw_schema).hexdigest() == (
        "1ffe4c5577974012f5fa02af14ea88df4b7146679df1abaaad497c8d9230ca8a"
    )
    schema = json.loads(raw_schema)
    schema["$ref"] = "#/$defs/JSONRPCErrorResponse"
    jsonschema.Draft202012Validator(schema).validate(frame)
    assert TypeAdapter(types.JSONRPCError).validate_python(frame).id == request_id


async def authenticate(wire):
    await wire.result("tools/call", {"name": "handshake", "arguments": {"secret": SECRET}})


@pytest.mark.parametrize("data", ERROR_DATA)
async def test_safe_error_retrieval_preserves_ordinary_wire_data(monkeypatch, data):
    gate = HandshakeGate(secret=SECRET)
    monkeypatch.setattr(stdio_runner, "_gate", gate)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    monkeypatch.setattr(stdio_runner, "sqlite_store", None)
    monkeypatch.setattr(stdio_runner, "initialization_error", None)
    registry = MCPTaskRegistry()
    error = {"code": -32601, "message": "Safe fixture error"}
    if data is EXPLICIT_NULL:
        error["data"] = None
    elif data is not None:
        error["data"] = data

    def safe_fault():
        if data is EXPLICIT_NULL:
            fault = SafeTaskProtocolError(-32601, error["message"])
            fault.error = types.ErrorData(code=-32601, message=error["message"], data=None)
            return fault
        return SafeTaskProtocolError(-32601, error["message"], data)

    validate_mode = stdio_runner.TaskRequest.validate_for_tool

    def fixture_fault_at_dispatch(self, tool):
        try:
            validate_mode(self, tool)
        except SafeTaskProtocolError:
            assert tool.name == "list_plugins"
            raise safe_fault() from None

    monkeypatch.setattr(stdio_runner.TaskRequest, "validate_for_tool", fixture_fault_at_dispatch)
    entered, released, pinned = anyio.Event(), anyio.Event(), anyio.Event()
    wait_for_update = registry.wait_for_update

    async def observe_reader(task_id):
        pinned.set()
        await wait_for_update(task_id)

    monkeypatch.setattr(registry, "wait_for_update", observe_reader)

    async def reindex(**kwargs):
        async def work(task):
            entered.set()
            await released.wait()
            raise safe_fault()

        return await kwargs["request_experimental"].run_task(work)

    monkeypatch.setattr(stdio_runner.tool_handlers, "handle_reindex", reindex)
    writes = {}
    write_error = JSONRPCDispatcher._write_error

    async def observe_write(self, request_id, error_data):
        writes[request_id] = error_data.model_dump(exclude_unset=True)
        await write_error(self, request_id, error_data)

    monkeypatch.setattr(JSONRPCDispatcher, "_write_error", observe_write)
    async with _connected(registry=registry, raw_stdio=True) as (wire, _):
        await authenticate(wire)
        ordinary_id = await wire.send("tools/call", {"name": "list_plugins", "task": {}})
        ordinary = await wire.receive(ordinary_id)
        assert_rpc_error(ordinary, ordinary_id, error)
        created = await wire.result("tools/call", {"name": "reindex", "task": {}})
        task_id = created["task"]["taskId"]
        await entered.wait()
        retrieve_id = await wire.send("tasks/result", {"taskId": task_id})
        await pinned.wait()
        get = await wire.result("tasks/get", {"taskId": task_id})
        assert get["status"] == "working"
        released.set()
        retrieved = await wire.receive(retrieve_id)
        assert_rpc_error(retrieved, retrieve_id, ordinary["error"])
        assert json.dumps(writes, sort_keys=True) == json.dumps(
            {ordinary_id: error, retrieve_id: error}, sort_keys=True
        )
        record = await registry.get_record(task_id)
        assert record.finished_at is not None and record.task.status == "failed"


@pytest.mark.parametrize("version", HANDSHAKE_VERSIONS)
async def test_task_result_matches_revision_specific_ordinary_projection(monkeypatch, version):
    monkeypatch.setattr(stdio_runner, "_gate", HandshakeGate(secret=""))

    async def dispatch(name, arguments, *, session=None, task_request=None):
        result = types.CallToolResult(
            _meta={"fixture": arguments["path"], RELATED_TASK_METADATA_KEY: {"taskId": "wrong"}},
            content=[types.TextContent(type="text", text=json.dumps(arguments))],
            structured_content=arguments,
            is_error=arguments["path"] == "refusal",
        )
        if task_request.is_task:

            async def work(task):
                return result

            return await task_request.run_task(work)
        return result

    monkeypatch.setattr(stdio_runner, "call_tool", dispatch)
    async with _connected(version, raw_stdio=True) as (wire, init):
        assert init["protocolVersion"] == version and "tasks" in init["capabilities"]
        tools = (await wire.result("tools/list", {}))["tools"]
        assert {
            tool["name"]
            for tool in tools
            if tool.get("execution", {}).get("taskSupport") == "optional"
        } == {"reindex", "write_summaries"}
        expected = {}
        for path in ("success", "refusal"):
            params = {"name": "reindex", "arguments": {"path": path}}
            ordinary = await wire.result("tools/call", params)
            task_id = (await wire.result("tools/call", {**params, "task": {}}))["task"]["taskId"]
            ordinary["_meta"][RELATED_TASK_METADATA_KEY] = {"taskId": task_id}
            expected[task_id] = ordinary
        for task_id in reversed(expected):
            result = await wire.result(
                "tasks/result",
                {"taskId": task_id, "_meta": {RELATED_TASK_METADATA_KEY: {"taskId": "wrong"}}},
            )
            assert result == expected[task_id]


async def test_task_rpc_gate_precedes_registry_and_forbidden_mode_precedes_setup(monkeypatch):
    gate = HandshakeGate(secret=SECRET)
    monkeypatch.setattr(stdio_runner, "_gate", gate)
    initialize = AsyncMock(side_effect=AssertionError("entered lazy initialization"))
    monkeypatch.setattr(stdio_runner, "initialize_services", initialize)
    monkeypatch.setattr(stdio_runner, "dispatcher", None)
    monkeypatch.setattr(stdio_runner, "sqlite_store", None)
    monkeypatch.setattr(stdio_runner, "initialization_error", None)
    original_verify = gate.verify
    verified = []

    def observe_verify(value):
        verified.append(value == SECRET)
        return original_verify(value)

    monkeypatch.setattr(gate, "verify", observe_verify)
    registry = MCPTaskRegistry(page_size=1)
    for task_id in ("known", "next"):
        await registry.create_task(types.TaskMetadata(), task_id)
    touched = []
    for method in ("get_task", "pin_result", "list_tasks", "request_cancellation"):
        actual = getattr(registry, method)

        def witness(*args, method=method, actual=actual, **kwargs):
            touched.append(method)
            return actual(*args, **kwargs)

        monkeypatch.setattr(registry, method, witness)
    probes = [
        (f"tasks/{method}", {"taskId": task_id})
        for method in ("get", "result", "cancel")
        for task_id in ("known", "missing")
    ] + [("tasks/list", params) for params in ({}, {"cursor": "known"}, {"cursor": "missing"})]
    denied = {
        "code": -32600,
        "message": "Handshake required",
        "data": {"code": "handshake_required"},
    }
    augmented_handshake = {"name": "handshake", "arguments": {"secret": SECRET}, "task": {}}
    forbidden = {
        "get_status": {},
        "search_code": {"query": "x"},
        "symbol_lookup": {"symbol": "x"},
        "list_plugins": {},
        "summarize_sample": {},
    }
    async with _connected(registry=registry, raw_stdio=True) as (wire, _):
        assert "tools" in await wire.result("tools/list", {})
        assert (await wire.request("tools/call", augmented_handshake))["error"]["code"] == -32601
        assert verified == []
        for tool, args in forbidden.items():
            reply = await wire.result("tools/call", {"name": tool, "arguments": args, "task": {}})
            assert reply["structuredContent"]["code"] == "handshake_required"
        for attempt in range(2):
            for method, params in probes:
                req = await wire.send(method, params)
                assert_rpc_error(await wire.receive(req), req, denied)
            if attempt == 0:
                await wire.result(
                    "tools/call", {"name": "handshake", "arguments": {"secret": "wrong"}}
                )
        assert touched == [] and verified == [False]
        await authenticate(wire)
        for tool, args in forbidden.items():
            reply = await wire.request("tools/call", {"name": tool, "arguments": args, "task": {}})
            assert reply["error"]["code"] == -32601
        first = await wire.result("tasks/list", {})
        assert first["nextCursor"] == "known"
        page = await wire.result("tasks/list", {"cursor": first["nextCursor"]})
        assert [item["taskId"] for item in page["tasks"]] == ["next"]
        assert await wire.result("tasks/list", {"cursor": "next"}) == {"tasks": []}
        for method, params in probes:
            if "missing" in params.values():
                assert (await wire.request(method, params))["error"]["code"] == -32602
        assert touched and verified == [False, True]
    initialize.assert_not_called()


async def test_unexpected_worker_error_is_sanitized_before_storage_and_retrieval(monkeypatch):
    monkeypatch.setattr(stdio_runner, "_gate", HandshakeGate(secret=""))
    registry = MCPTaskRegistry()
    settled = anyio.Event()
    original_settle = registry.settle
    sentinel = "TASKS_PRIVATE_WORKER_SENTINEL"

    async def observe_settle(*args):
        value = await original_settle(*args)
        settled.set()
        return value

    async def dispatch(name, arguments, *, session=None, task_request=None):
        async def work(task):
            raise MCPError(-32601, sentinel, {"private": sentinel})

        return await task_request.run_task(work)

    monkeypatch.setattr(registry, "settle", observe_settle)
    monkeypatch.setattr(stdio_runner, "call_tool", dispatch)
    async with _connected(registry=registry, raw_stdio=True) as (wire, _):
        created = await wire.result("tools/call", {"name": "reindex", "task": {}})
        task_id = created["task"]["taskId"]
        await settled.wait()
        record = await registry.get_record(task_id)
        error = {"code": -32603, "message": "The server could not complete the tool call."}
        assert sentinel not in repr(record)
        assert record.wire_error.model_dump(exclude_none=True) == error
        assert record.terminal_result is None and record.task.status == "failed"
        request_id = await wire.send("tasks/result", {"taskId": task_id})
        assert_rpc_error(await wire.receive(request_id), request_id, error)
        task = await wire.result("tasks/get", {"taskId": task_id})
        assert task["statusMessage"] == error["message"]
        assert sentinel not in json.dumps(wire.responses)


async def test_cancel_notification_stays_unchanged_until_and_after_worker_exit(monkeypatch):
    monkeypatch.setattr(stdio_runner, "_gate", HandshakeGate(secret=""))
    registry = MCPTaskRegistry(max_tasks=1)
    entered, release, parked = anyio.Event(), anyio.Event(), anyio.Event()
    wait_for_update = registry.wait_for_update

    async def observe_wait(task_id):
        parked.set()
        await wait_for_update(task_id)

    async def dispatch(name, arguments, *, session=None, task_request=None):
        async def work(task):
            await task.update_status("first fixture operation")
            await task.update_status("second fixture operation")
            entered.set()
            await release.wait()
            await task.update_status("late fixture operation")
            return types.CallToolResult(content=[types.TextContent(type="text", text="fixture")])

        return await task_request.run_task(work)

    monkeypatch.setattr(registry, "wait_for_update", observe_wait)
    monkeypatch.setattr(stdio_runner, "call_tool", dispatch)
    async with _connected(registry=registry, raw_stdio=True) as (wire, _):
        task_id = (await wire.result("tools/call", {"name": "reindex", "task": {}}))["task"][
            "taskId"
        ]
        await entered.wait()
        request_id = await wire.send("tasks/result", {"taskId": task_id})
        await parked.wait()
        try:
            cancelled = await wire.result("tasks/cancel", {"taskId": task_id})
            assert cancelled["status"] == "cancelled"
            assert await wire.result("tasks/get", {"taskId": task_id}) == cancelled
            assert not any(reply_id == request_id for _, reply_id, _ in wire.responses)
        finally:
            release.set()
        assert (await wire.receive(request_id))["result"]["content"][0]["text"] == "fixture"
        assert await wire.result("tasks/get", {"taskId": task_id}) == cancelled
        statuses = [
            frame["params"]
            for frame in wire.notifications
            if frame["method"] == "notifications/tasks/status"
        ]
        assert [row["statusMessage"] for row in statuses] == [
            "first fixture operation",
            "second fixture operation",
            cancelled["statusMessage"],
        ]
        assert statuses[-1] == cancelled


async def test_same_tool_safe_errors_retrieve_in_reverse_order(monkeypatch):
    monkeypatch.setattr(stdio_runner, "_gate", HandshakeGate(secret=""))
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    monkeypatch.setattr(stdio_runner, "initialization_error", None)
    errors = {
        "first": {"code": -32601, "message": "Safe first fixture", "data": False},
        "second": {"code": -32601, "message": "Safe second fixture", "data": 0},
    }
    entered = {key: anyio.Event() for key in errors}
    release = {key: anyio.Event() for key in errors}

    async def reindex(**kwargs):
        case = kwargs["arguments"]["path"]

        async def work(task):
            entered[case].set()
            with anyio.fail_after(5):
                await release[case].wait()
            error = errors[case]
            raise SafeTaskProtocolError(error["code"], error["message"], error["data"])

        return await kwargs["request_experimental"].run_task(work)

    monkeypatch.setattr(stdio_runner.tool_handlers, "handle_reindex", reindex)
    async with _connected(raw_stdio=True) as (wire, _):
        tasks = {}
        for case in errors:
            admitted = await wire.result(
                "tools/call",
                {
                    "name": "reindex",
                    "arguments": {"path": case},
                    "task": {},
                },
            )
            tasks[case] = admitted["task"]["taskId"]
            with anyio.fail_after(3):
                await entered[case].wait()
        assert tasks["first"] != tasks["second"]
        assert (await wire.result("tasks/cancel", {"taskId": tasks["second"]}))[
            "status"
        ] == "cancelled"
        for case, conflicting, expected_status in (
            ("second", "first", "cancelled"),
            ("first", "second", "failed"),
        ):
            request = await wire.send(
                "tasks/result",
                {
                    "taskId": tasks[case],
                    "_meta": {RELATED_TASK_METADATA_KEY: {"taskId": tasks[conflicting]}},
                },
            )
            release[case].set()
            assert_rpc_error(await wire.receive(request), request, errors[case])
            terminal = await wire.result("tasks/get", {"taskId": tasks[case]})
            assert terminal["taskId"] == tasks[case] and terminal["status"] == expected_status
