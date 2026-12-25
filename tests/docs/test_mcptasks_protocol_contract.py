"""MCPTASKS protocol contract checks."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import mcp.types as types

from mcp_server.cli.stdio_runner import _build_server, _build_tool_list, _initialization_options
from mcp_server.cli.task_runtime import TaskRuntime
from mcp_server.storage.mcp_task_registry import MCPTaskRegistry


def _tool_map():
    return {tool.name: tool for tool in _build_tool_list()}


def test_only_reindex_and_write_summaries_opt_into_task_augmented_execution():
    tools = _tool_map()
    assert tools["reindex"].execution is not None
    assert tools["reindex"].execution.task_support == "optional"
    assert tools["write_summaries"].execution is not None
    assert tools["write_summaries"].execution.task_support == "optional"
    for tool_name in (
        "symbol_lookup",
        "search_code",
        "get_status",
        "list_plugins",
        "summarize_sample",
        "handshake",
    ):
        assert tools[tool_name].execution is None


def test_server_capabilities_advertise_task_surface_when_enabled():
    # mcp 2.x removed the SDK tasks runtime; the repo-owned TaskRuntime keeps
    # the v1 capability and the tasks/* methods (Consiliency/Code-Index-MCP#124).
    server = _build_server(TaskRuntime(MCPTaskRegistry()))

    capabilities = _initialization_options(server).capabilities
    assert capabilities.tasks is not None
    assert capabilities.tasks.list is not None
    assert capabilities.tasks.cancel is not None
    assert capabilities.tasks.requests is not None
    assert capabilities.tasks.requests.tools is not None
    assert capabilities.tasks.requests.tools.call is not None
    for method in ("tasks/get", "tasks/result", "tasks/list", "tasks/cancel"):
        assert server.get_request_handler(method) is not None


def test_server_without_task_runtime_advertises_no_task_surface():
    server = _build_server(None)

    assert _initialization_options(server).capabilities.tasks is None
    assert server.get_request_handler("tasks/get") is None


def test_call_tool_request_params_expose_task_metadata_field():
    params = types.CallToolRequestParams(name="reindex", arguments={}, task=types.TaskMetadata())
    assert params.task is not None


def test_claims_cancel_guidance_matches_sealed_pmcp_outcomes() -> None:
    checkout = Path(__file__).resolve().parents[2]
    projection = json.loads(
        (checkout / "tests/fixtures/mcp/claims-pmcp-cancel-projection.json").read_bytes()
    )
    sealed_path = os.getenv("MCP_CLAIMS_SEALED_PMCP_CANCEL")
    if sealed_path:
        original = Path(sealed_path).read_bytes()
        assert hashlib.sha256(original).hexdigest() == projection["receipt_sha256"]
        sessions = json.loads(original)["sessions"]
        for mode, cases in projection["sessions"].items():
            assert set(cases) == {"unknown_cancel", "terminal_cancel"} | (
                {"race_cancel"} if mode == "gated" else set()
            )
            for name, projected in cases.items():
                case = sessions[mode]["cases"][name]
                correlation = sessions[mode]["correlation"][name]
                assert projected == {
                    "wrapper": case["wrapper"],
                    "ok": case["ok"],
                    "wrapper_rpc_code": case["envelope"]["rpc_code"],
                    "backend": case["backend"],
                    "disposition": correlation["disposition"],
                    "usable_result": correlation["usable_result"],
                    "task_status": correlation["gateway"]["task_status"],
                }

    guidance = (
        (checkout / "docs/status/MCP_COMPATIBILITY_EVALUATION.md")
        .read_text()
        .split("### Operator guidance", 1)[1]
        .split("November directory reindex", 1)[0]
    )
    labels = {
        "unknown_cancel": "Unknown cancel",
        "terminal_cancel": "Already-completed cancel",
        "race_cancel": "Forwarded completion-race cancel",
    }
    for cases in projection["sessions"].values():
        for name, case in cases.items():
            (line,) = [
                line for line in guidance.splitlines() if line.startswith(f"- **{labels[name]}**")
            ]
            assert case["wrapper"] == "gateway.tasks_cancel"
            assert f"wrapper `ok: {json.dumps(case['ok'])}`" in line
            assert case["wrapper_rpc_code"] is None
            assert case["usable_result"] is False and "no usable result" in line
            if case["disposition"] == "local":
                assert not case["backend"]
                assert "is local" in line or "local acknowledgement" in line
                assert "no RPC code, no backend frame" in line
            else:
                (backend,) = case["backend"]
                assert backend["method"] == "tasks/cancel"
                assert f"backend RPC `{backend['rpc_code']}`" in line
                assert "no wrapper RPC code" in line
            if case["task_status"] is not None:
                assert f"task status `{case['task_status']}`" in line
