"""Capture the narrow TASKS expiry witness from a private install of the R4 wheel.

Run outside the checkout with Python -I and the pinned SDK dependencies.
"""

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile


def no_network(event: str, args: tuple) -> None:
    if event in {"socket.connect", "socket.sendto"}:
        import socket

        if args[0].family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError("Network access during expiry fixture")


async def observe() -> dict:
    import anyio
    from mcp import types

    from mcp_server.cli import stdio_runner
    from mcp_server.cli.handshake import HandshakeGate
    from mcp_server.cli.task_runtime import RELATED_TASK_METADATA_KEY
    from mcp_server.storage import mcp_task_registry as storage
    from tests.test_mcp2_stdio_wire import _connected
    from tests.test_mcp_task_registry_settlement import Clock
    from tests.test_mcp_task_result_contract import assert_rpc_error

    async def reindex(**kwargs):
        async def work(_):
            return types.CallToolResult(content=[types.TextContent(type="text", text="expiry fixture")])

        return await kwargs["request_experimental"].run_task(work)

    registry = storage.MCPTaskRegistry(min_ttl_ms=1000, max_ttl_ms=5000)
    requests = []
    with (
        patch.object(Clock, "current", datetime(2026, 1, 1, tzinfo=timezone.utc)),
        patch.object(storage, "datetime", Clock),
        patch.object(stdio_runner, "_gate", HandshakeGate(secret="")),
        patch.object(stdio_runner, "dispatcher", object()),
        patch.object(stdio_runner, "sqlite_store", None),
        patch.object(stdio_runner, "initialization_error", None),
        patch.object(stdio_runner.tool_handlers, "handle_reindex", reindex),
    ):
        async with _connected(registry=registry, raw_stdio=True) as (wire, init):
            assert init["protocolVersion"] == "2025-11-25"
            admission = await wire.request("tools/call", {"name": "reindex", "task": {"ttl": 1000}})
            task = admission["result"]["task"]
            task_id = task["taskId"]
            assert task["status"] == "working" and task["ttl"] == 1000
            with anyio.fail_after(10):
                while (settled := await registry.get_task(task_id)).status == "working":
                    await anyio.sleep(0)
            assert settled.status == "completed"
            params = {"taskId": task_id}
            task_digest = hashlib.sha256(task_id.encode()).hexdigest()
            requests.append({"method": "tools/call", "request": 2, "response": admission["id"],
                             "task_sha256": task_digest, "status": "working"})
            for offset in (999, 1000):
                Clock.advance(offset if offset == 999 else 1)
                request = await wire.send("tasks/result", params)
                reply = await wire.receive(request)
                row = {"method": "tasks/result", "request": request, "response": reply["id"],
                       "task_sha256": task_digest, "clock_ms": offset}
                if offset == 999:
                    result = reply["result"]
                    assert result["content"] == [{"type": "text", "text": "expiry fixture"}]
                    assert result["isError"] is False
                    assert result["_meta"][RELATED_TASK_METADATA_KEY] == params
                    row.update(related_task_sha256=task_digest, result_present=True, rpc_code=None)
                else:
                    assert_rpc_error(reply, request, {"code": -32602, "message": "Task not found"})
                    row.update(related_task_sha256=None, result_present=False, rpc_code=-32602)
                requests.append(row)
    return {"protocol": init["protocolVersion"], "ttl_ms": task["ttl"], "trace": requests}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("install_root", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    sys.addaudithook(no_network)
    install_root = args.install_root.resolve()
    sys.path.insert(0, str(install_root))
    import anyio

    from mcp_server.cli import stdio_runner

    assert Path(stdio_runner.__file__).resolve().is_relative_to(install_root)
    assert version("mcp") == version("mcp-types") == "2.3.0"
    with ZipFile(args.wheel) as archive:
        runtime = [name for name in archive.namelist()
                   if name.startswith(("mcp_server/", "baml_sdk/")) and not name.endswith("/")]
        assert len(runtime) == 432
        assert all((install_root / name).read_bytes() == archive.read(name) for name in runtime)
    sys.path.append(str(Path(__file__).resolve().parents[1]))
    evidence = {
        "schema": "mcp_protocol_tasks_expiry_wire.v1",
        "fixture": "installed_r4/controlled_clock_expiry",
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "wheel_sha256": hashlib.sha256(args.wheel.read_bytes()).hexdigest(),
        "installed_runtime_files": len(runtime),
        "mcp": version("mcp"),
        "mcp_types": version("mcp-types"),
        **anyio.run(observe),
    }
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(evidence, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
