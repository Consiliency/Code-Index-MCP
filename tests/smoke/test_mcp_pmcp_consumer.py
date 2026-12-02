"""Exercise real PMCP wrappers against a disposable installed STDIO entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from scripts.installed_runtime_smoke import command, environment, prepare
from scripts.protocol_receipts import CATALOG, digest, load, projection_digest, publish

SERVER = "tools-fixture"
MISSING = "tools_receipt_missing"
PROTOCOL = "2025-11-25"
KNOWN_METHODS = {
    "initialize",
    "server/discover",
    "tools/list",
    "tools/call",
    "tasks/list",
    "tasks/get",
    "tasks/result",
    "tasks/cancel",
    "tools/receipt_missing",
}
WRAPPERS = {
    "gateway.catalog_search",
    "gateway.describe",
    "gateway.invoke",
    "gateway.tasks_list",
    "gateway.tasks_get",
    "gateway.tasks_result",
    "gateway.tasks_cancel",
}


def reply_shape(message: dict) -> dict:
    """Project protocol metadata only. Never publish arbitrary strings or content."""
    result = message.get("result", {})
    error = message.get("error", {})
    version = result.get("protocolVersion")
    flag = result.get("isError")
    code = error.get("code")
    return {
        "rpc_code": code if type(code) is int else None,
        "tool_error": flag if isinstance(flag, bool) else None,
        "protocol": version if version in {PROTOCOL, "2026-07-28"} else None,
    }


def relay(entrypoint: str, trace: Path, cwd: Path) -> None:
    """Proxy bytes unchanged and record correlated metadata from the installed child."""
    with (
        subprocess.Popen(
            [entrypoint, "stdio"],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as child,
        trace.open("a") as stream,
    ):
        guard = threading.Lock()
        pending = {}

        def ingress() -> None:
            try:
                for line in sys.stdin.buffer:
                    message = json.loads(line)
                    method = message.get("method")
                    if "id" in message and method in KNOWN_METHODS:
                        name = message.get("params", {}).get("name")
                        operation = name if name in (*CATALOG, MISSING) else None
                        with guard:
                            pending[message["id"]] = (method, operation)
                    child.stdin.write(line)
                    child.stdin.flush()
            finally:
                child.stdin.close()

        reader = threading.Thread(target=ingress, daemon=True)
        reader.start()
        for line in child.stdout:
            message = json.loads(line)
            with guard:
                request = pending.pop(message.get("id"), None)
                if request is not None:
                    stream.write(
                        json.dumps(
                            {
                                "method": request[0],
                                "tool": request[1],
                                **reply_shape(message),
                            }
                        )
                        + "\n"
                    )
                    stream.flush()
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()


class Wire:
    def __init__(self, child: asyncio.subprocess.Process):
        self.child = child
        self.sequence = 0

    async def send(self, message: dict) -> None:
        self.child.stdin.write(
            json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n"
        )
        await self.child.stdin.drain()

    async def call(self, method: str, params: dict | None = None) -> dict:
        self.sequence += 1
        await self.send({"id": self.sequence, "method": method, "params": params or {}})
        async with asyncio.timeout(35):
            while line := await self.child.stdout.readline():
                message = json.loads(line)
                if message.get("id") == self.sequence and "method" not in message:
                    return message
                assert "id" not in message
        raise AssertionError("stdio stream ended before response")

    async def initialize(self, era: str = PROTOCOL) -> str:
        reply = await self.call(
            "initialize",
            {
                "protocolVersion": era,
                "capabilities": {},
                "clientInfo": {"name": "tools-receipt", "version": "1"},
            },
        )
        version = reply["result"]["protocolVersion"]
        await self.send({"method": "notifications/initialized"})
        return version


@contextlib.asynccontextmanager
async def open_wire(
    argv: list[str], cwd: Path, env: dict, *, install: dict | None = None
):
    child = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stderr=subprocess.PIPE if install else subprocess.DEVNULL,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        limit=1024 * 1024,
    )
    drain = None
    try:
        if install:
            async with asyncio.timeout(20):
                async for line in child.stderr:
                    if line.startswith(b"MCP_PROTOCOL_STARTUP "):
                        witness = json.loads(line.partition(b" ")[2])
                        break
                else:
                    raise AssertionError("installed child omitted startup evidence")

            async def discard_stderr():
                async for _ in child.stderr:
                    pass

            drain = asyncio.create_task(discard_stderr())
            python = Path(install["python"])
            assert witness["pid"] == child.pid
            assert witness["prefix"] == str(python.parent.parent)
            assert witness["executable"] == str(python.resolve())
            assert (
                witness["versions"]["mcp"]
                == witness["versions"]["mcp-types"]
                == "2.3.0"
            )
            assert (
                witness["workers"] == 2 and witness["memory_bytes"] == 512 * 1024 * 1024
            )
            for module in ("project", "sdk", "types"):
                assert Path(witness["modules"][module]).is_relative_to(
                    python.parent.parent
                )
        yield Wire(child)
    finally:
        child.stdin.close()
        try:
            assert await asyncio.wait_for(child.wait(), 10) == 0
        except TimeoutError:
            child.kill()
            await child.wait()
            raise
        finally:
            if drain is not None:
                await drain


def tool_text(result: dict):
    return json.loads("".join(item["text"] for item in result["content"]))


async def inspect_gateway(
    launcher: Path,
    python: Path,
    entrypoint: Path,
    root: Path,
    secret: str | None,
    *,
    task_fixture: bool = False,
) -> dict:
    root = root.resolve()
    root.mkdir(mode=0o700)
    env = environment(root)
    env.update(
        {
            "PYTHON_DOTENV_DISABLED": "1",
            "PYTHONNOUSERSITE": "1",
            "MCP_MAX_PLUGIN_WORKERS": "2",
            "MCP_MAX_MEMORY_MB": "512",
            "OMP_NUM_THREADS": "2",
            "OPENBLAS_NUM_THREADS": "2",
            "MKL_NUM_THREADS": "2",
            "RAYON_NUM_THREADS": "2",
        }
    )
    if task_fixture:
        (root / "mcp_server.log").symlink_to(os.devnull)
        prepare(root, str(entrypoint))
        fixture = root / "fixture"
        (fixture / "unsupported.tools-fixture").write_text("fixture without an indexing grammar\n")
        command(["git", "-C", str(fixture), "add", "."], root)
        command([
            "git", "-C", str(fixture), "-c", "user.name=Smoke",
            "-c", "user.email=smoke@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", "Add synthetic unsupported file",
        ], root)
        subprocess.run(
            [str(entrypoint), "repository", "sync", "--force-full"],
            cwd=root / "fixture", env=env, check=True, timeout=120,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    for folder in (("locks", "project") if task_fixture else ("home", "locks", "project")):
        (root / folder).mkdir(mode=0o700)
    config = root / "project" / ".mcp.json"
    policy = root / "policy.json"
    trace = root / "trace.jsonl"
    trace.touch(mode=0o600, exist_ok=False)
    backend_env = dict(env)
    if secret is not None:
        backend_env["MCP_CLIENT_SECRET"] = secret
    publish(
        config,
        {
            "autoStart": [SERVER],
            "mcpServers": {
                SERVER: {
                    "command": str(python),
                    "args": [
                        str(Path(__file__).resolve()),
                        "--relay",
                        str(entrypoint),
                        str(trace),
                        str(root),
                    ],
                    "env": backend_env,
                }
            },
        },
    )
    publish(
        policy,
        {"servers": {"allowlist": [SERVER]}, "tools": {"allowlist": [f"{SERVER}::*"]}},
    )
    subprocess.run(
        [str(launcher), "trust", "approve", str(config)],
        cwd=config.parent,
        env=env,
        check=True,
        timeout=15,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    argv = [
        str(launcher),
        "-p",
        str(config.parent),
        "-c",
        str(config),
        "--policy",
        str(policy),
        "--lock-dir",
        str(root / "locks"),
        "--max-concurrent-spawns",
        "1",
        "--log-level",
        "error",
    ]

    def frames() -> list[dict]:
        return [json.loads(line) for line in trace.read_text().splitlines()]

    async with open_wire(argv, config.parent, env) as wire:
        gateway_protocol = await wire.initialize()
        assert gateway_protocol == PROTOCOL
        tools = await wire.call("tools/list")
        assert WRAPPERS <= {tool["name"] for tool in tools["result"]["tools"]}
        observations = {}

        async def observe(case: str, wrapper: str, args: dict) -> dict:
            offset = len(frames())
            reply = await wire.call("tools/call", {"name": wrapper, "arguments": args})
            payload = tool_text(reply["result"]) if "result" in reply else {}
            after = frames()[offset:]
            observations[case] = {
                "wrapper": wrapper,
                "ok": payload.get("ok") is True,
                "envelope": reply_shape(reply),
                "backend": after,
            }
            return payload

        def args(name: str, arguments: dict | None = None, **options) -> dict:
            return {
                "tool_id": f"{SERVER}::{name}",
                "arguments": arguments or {},
                **options,
            }

        catalog = await observe(
            "catalog",
            "gateway.catalog_search",
            {
                "filters": {"server": SERVER},
                "limit": 100,
            },
        )
        assert {row["tool_name"] for row in catalog["results"]} == set(CATALOG)
        await observe(
            "describe", "gateway.describe", {"tool_id": args("list_plugins")["tool_id"]}
        )
        if secret is not None:
            await observe("locked", "gateway.tasks_list", {"server_name": SERVER})
            await observe(
                "wrong_secret", "gateway.invoke", args("handshake", {"secret": "wrong"})
            )
            await observe("still_locked", "gateway.tasks_list", {"server_name": SERVER})
            await observe(
                "authorized", "gateway.invoke", args("handshake", {"secret": secret})
            )
        ordinary = await observe("ordinary", "gateway.invoke", args("list_plugins"))
        assert ordinary["ok"] is True and ordinary["result"]
        [forwarded] = observations["ordinary"]["backend"]
        assert (
            forwarded["method"] == "tools/call" and forwarded["tool"] == "list_plugins"
        )
        assert forwarded["rpc_code"] is None and forwarded["tool_error"] is False
        missing = await observe("unknown_tool", "gateway.invoke", args(MISSING))
        assert missing["ok"] is False and observations["unknown_tool"]["backend"] == []
        await observe("invalid_args", "gateway.invoke", args("search_code"))
        await observe(
            "forbidden_task",
            "gateway.invoke",
            args("list_plugins", task={"ttl": 60000}),
        )
        await observe(
            "invalid_cursor",
            "gateway.tasks_list",
            {
                "server_name": SERVER,
                "cursor": "invalid-cursor",
            },
        )
        for operation in ("get", "result", "cancel"):
            await observe(
                f"unknown_{operation}",
                f"gateway.tasks_{operation}",
                {
                    "server_name": SERVER,
                    "task_id": "missing-task",
                },
            )
        if task_fixture:
            source = root / "fixture" / "smoke.py"
            rejected = root / "fixture" / "unsupported.tools-fixture"

            async def submit(label: str, path: Path) -> dict:
                created = await observe(
                    f"{label}_start", "gateway.invoke",
                    args("reindex", {"path": str(path)}, task={"ttl": 120000}),
                )
                assert created["ok"] and created["task"]["status"] == "working"
                return {"server_name": SERVER, "task_id": created["task"]["task_id"]}

            async def finish(label: str, task: dict, status: str) -> None:
                await observe(f"{label}_result", "gateway.tasks_result", task)
                terminal = await observe(f"{label}_terminal", "gateway.tasks_get", task)
                assert terminal["ok"] and terminal["task"]["status"] == status

            normal = await submit("normal", source)
            await finish("normal", normal, "completed")
            await observe("terminal_cancel", "gateway.tasks_cancel", normal)
            assert observations["terminal_cancel"]["backend"] == []

            writer_lock = source.parent / ".mcp-index" / "writer.lock"
            with writer_lock.open("rb") as hold:
                fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
                active = await submit("active", source)
                working = await observe("active_working", "gateway.tasks_get", active)
                assert working["ok"] and working["task"]["status"] == "working"
                await observe("active_cancel", "gateway.tasks_cancel", active)
                assert any(frame["method"] == "tasks/cancel" for frame in
                           observations["active_cancel"]["backend"])
                # The backend task observer polls the cancellation request.
                # Keep the cross-process lock through an observed cancel result.
                await asyncio.sleep(0.15)
                fcntl.flock(hold, fcntl.LOCK_UN)
            await finish("active", active, "cancelled")

            failed = await submit("failed", rejected)
            await finish("failed", failed, "failed")
        later = await observe("later", "gateway.invoke", args("list_plugins"))
        assert later["ok"] is True
        startup = [
            frame["protocol"] for frame in frames() if frame["method"] == "initialize"
        ]
        assert startup and set(startup) == {PROTOCOL}
    async with open_wire([str(entrypoint), "stdio"], root, backend_env) as direct:
        assert await direct.initialize() == PROTOCOL
        if secret is not None:
            await direct.call(
                "tools/call", {"name": "handshake", "arguments": {"secret": secret}}
            )
        unknown_tool = await direct.call(
            "tools/call", {"name": MISSING, "arguments": {}}
        )
        unknown_method = await direct.call("tools/receipt_missing")
        direct_unknown = reply_shape(unknown_tool)
        direct_method = reply_shape(unknown_method)
        if direct_unknown["rpc_code"] == -32602:
            assert unknown_tool["error"]["data"] == {"available_tools": list(CATALOG)}
        assert direct_method["rpc_code"] == -32601
    return {
        "gateway_protocol": gateway_protocol,
        "backend_protocol": startup[0],
        "cases": observations,
        "direct_unknown_tool": direct_unknown,
        "direct_unknown_method": direct_method,
    }


@pytest.mark.asyncio
async def test_pmcp_task_lifecycle_checkpoint() -> None:
    if os.environ.get("MCP_TOOLS_TASK_CHECKPOINT") != "1":
        pytest.skip("requires the separate hosted task lifecycle fixture")
    root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
    install_root = Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"])
    installation = load(install_root / "install.json")
    launcher = Path(os.environ["MCP_TOOLS_PMCP"])
    checkpoint = os.environ["MCP_PROTOCOL_CHECKPOINT"]
    assert checkpoint in {"before", "after-tools"}
    assert digest(Path(installation["wheel"])) == installation["wheel_sha256"]
    with tempfile.TemporaryDirectory(prefix="pmcp-task-fixture-", dir=root) as scratch:
        session = await inspect_gateway(
            launcher, Path(sys.executable), Path(installation["entrypoint"]),
            Path(scratch) / "gated", secrets.token_urlsafe(36), task_fixture=True,
        )
    payload = {
        "schema": "mcp_protocol_pmcp_tasks.v1",
        "checkpoint": checkpoint,
        "source_revision": installation["source_revision"],
        "wheel_sha256": installation["wheel_sha256"],
        "gateway_wheel_sha256": os.environ["MCP_TOOLS_PMCP_WHEEL_SHA256"],
        "session": session,
    }
    payload["projection_sha256"] = projection_digest(payload)
    publish(root / f"pmcp-tasks-{checkpoint}.json", payload)


@pytest.mark.asyncio
async def test_pmcp_checkpoint() -> None:
    if os.environ.get("MCP_PROTOCOL_PHASE") != "TOOLS":
        pytest.skip("requires the admitted TOOLS qualification environment")
    root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
    installation = load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
    launcher = Path(os.environ["MCP_TOOLS_PMCP"])
    entrypoint = Path(installation["entrypoint"])
    checkpoint = os.environ["MCP_PROTOCOL_CHECKPOINT"]
    assert checkpoint in {"before", "after-tools"}
    wheel = Path(installation["wheel"])
    assert digest(wheel) == installation["wheel_sha256"]
    assert digest(entrypoint) == installation["entrypoint_sha256"]
    version = subprocess.run(
        [str(launcher), "--version"],
        cwd=root,
        env=environment(root),
        check=True,
        timeout=15,
        capture_output=True,
    )
    assert version.stdout.strip() == b"pmcp 3.0.3"
    started = time.monotonic_ns()
    sessions = {}
    with tempfile.TemporaryDirectory(prefix="pmcp-fixture-", dir=root) as scratch:
        for label, secret in (("open", None), ("gated", secrets.token_urlsafe(36))):
            sessions[label] = await inspect_gateway(
                launcher,
                Path(sys.executable),
                entrypoint,
                Path(scratch) / label,
                secret,
            )
            unknown = sessions[label]["direct_unknown_tool"]
            if checkpoint == "before":
                assert unknown["rpc_code"] is None and unknown["tool_error"] is True
            else:
                assert unknown["rpc_code"] == -32602 and unknown["tool_error"] is None
    payload = {
        "schema": "mcp_protocol_pmcp.v1",
        "checkpoint": checkpoint,
        "source_revision": installation["source_revision"],
        "lock_sha256": installation["lock_sha256"],
        "wheel_sha256": installation["wheel_sha256"],
        "gateway_version": "3.0.3",
        "gateway_wheel_sha256": os.environ["MCP_TOOLS_PMCP_WHEEL_SHA256"],
        "gateway_entrypoint_sha256": digest(launcher),
        "config_sha256": projection_digest(
            {
                "gateway": "3.0.3",
                "server": SERVER,
                "transport": "stdio",
                "sessions": ["open", "gated"],
                "plugin_workers": 2,
                "plugin_memory_mb": 512,
            }
        ),
        "nonce": secrets.token_hex(16),
        "owner": os.getuid(),
        "elapsed_ns": time.monotonic_ns() - started,
        "sessions": sessions,
    }
    payload["projection_sha256"] = projection_digest(payload)
    publish(root / f"pmcp-{checkpoint}.json", payload)


if __name__ == "__main__":
    assert len(sys.argv) == 5 and sys.argv[1] == "--relay"
    relay(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
