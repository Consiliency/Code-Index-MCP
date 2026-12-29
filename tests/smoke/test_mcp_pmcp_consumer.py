"""Exercise real PMCP wrappers against a disposable installed STDIO entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from scripts.installed_runtime_smoke import SOURCE, environment, prepare
from scripts.protocol_receipts import (
    CATALOG,
    audit_fixture_tree,
    digest,
    load,
    pmcp_dependency_digest,
    private,
    projection_digest,
    publish,
)

SERVER = "tools-fixture"
MISSING = "tools_receipt_missing"
PROTOCOL = "2025-11-25"
ERAS = ("2024-11-05", "2025-03-26", PROTOCOL, "2026-07-28")
MODERN_META = {
    "_meta": {
        "io.modelcontextprotocol/protocolVersion": ERAS[-1],
        "io.modelcontextprotocol/clientInfo": {"name": "tools-receipt", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
}
TASK_LIMIT = 256
SAFE_FAULT = {
    "code": -32602,
    "message": "TASKS fixture settled safe fault",
    "data": {"retryable": False, "fixture": "injected-reindex-worker"},
}


def safe_fault_backend(entrypoint: str, error: dict) -> None:
    """Run the installed entrypoint with a single fixture-owned worker fault."""
    import runpy
    import sys
    from pathlib import Path

    from mcp_server.cli import tool_handlers
    from mcp_server.cli.task_runtime import SafeTaskProtocolError

    run_reindex = tool_handlers.run_reindex_task

    async def fault_once(**kwargs):
        marker = Path.cwd() / "safe-fault-armed"
        if kwargs["target_path"].name == "outside.py" and marker.is_file():
            marker.unlink()
            raise SafeTaskProtocolError(**error)
        return await run_reindex(**kwargs)

    tool_handlers.run_reindex_task = fault_once
    sys.argv = [entrypoint, "stdio"]
    runpy.run_path(entrypoint, run_name="__main__")


@contextlib.contextmanager
def audited_gateway_scratch(root: Path, prefix: str, sessions: tuple[str, ...]):
    """Audit transient gateway files after shutdown and before deletion."""
    with tempfile.TemporaryDirectory(prefix=prefix, dir=root) as name:
        scratch = Path(name)
        # The fixture writes this private configuration, including synthetic auth.
        config_inputs = frozenset(scratch / label / "project" / ".mcp.json" for label in sessions)
        try:
            yield scratch
        finally:
            for config in config_inputs:
                if config.exists() or config.is_symlink():
                    private(config)
            audit_fixture_tree(scratch, config_inputs, allow_discard_sink=True)


CONTROL_OUTCOMES = {
    "catalog": (False, []),
    "describe": (False, []),
    "ordinary": (True, [("tools/call", "list_plugins", None, False)]),
    "unknown_tool": (False, []),
    "invalid_args": (False, []),
    "forbidden_task": (False, []),
    "invalid_cursor": (False, [("tasks/list", None, 0, None)]),
    "unknown_get": (False, [("tasks/get", None, -32602, None)]),
    "unknown_result": (False, [("tasks/result", None, -32602, None)]),
    "unknown_cancel": (False, []),
    "later": (True, [("tools/call", "list_plugins", None, False)]),
}
GATED_OUTCOMES = {
    "locked": (True, [("tasks/list", None, None, None)]),
    "wrong_secret": (True, [("tools/call", "handshake", None, True)]),
    "still_locked": (True, [("tasks/list", None, None, None)]),
    "authorized": (True, [("tools/call", "handshake", None, False)]),
}
PREAUTH_TASK_OUTCOMES = {
    "locked_unknown_get": (False, [("tasks/get", None, -32602, None)]),
    "locked_unknown_result": (False, [("tasks/result", None, -32602, None)]),
    "locked_unknown_cancel": (False, []),
}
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


def task_shape(message: dict) -> dict:
    """Allowlist semantic observations without retaining IDs or payload text."""
    result = message.get("result", {})
    task = result.get("task") or result
    status = task.get("status")
    serialized = json.dumps(message).lower()
    return {
        "task_status": (
            status if status in {"working", "completed", "failed", "cancelled"} else None
        ),
        "capacity": "too many tasks (" in serialized,
        "retry": "retry after one finishes" in serialized,
        "summary_unavailable": "summarization not available" in serialized,
        "terminal_cancel_refused": "cannot cancel task in terminal state" in serialized,
        "invalid_query_required": all(
            token in serialized for token in ("query", "required property")
        ),
        "handshake_required": "handshake_required" in serialized,
    }


def task_id_digest(value: object) -> str | None:
    return projection_digest(value) if isinstance(value, str) and value else None


def is_reindex_failure(result: object) -> bool:
    return (
        isinstance(result, dict)
        and result.get("isError") is True
        and isinstance(result.get("structuredContent"), dict)
        and result["structuredContent"].get("code") == "reindex_failed"
        and result["structuredContent"].get("mutation_performed") is False
    )


def tasks_reply_identity(message: dict) -> dict:
    result = message.get("result", {})
    task = result.get("task") or result
    related = result.get("_meta", {}).get("io.modelcontextprotocol/related-task", {})
    content = result.get("content")
    return {
        "result_present": "result" in message,
        "reindex_failed": is_reindex_failure(result),
        "task_sha256": task_id_digest(task.get("taskId")),
        "related_task_sha256": task_id_digest(related.get("taskId")),
        "text_only_result": (
            isinstance(content, list)
            and bool(content)
            and all(set(item) == {"type", "text"} and item["type"] == "text" for item in content)
            and "structuredContent" not in result
            and "task" not in result
        ),
    }


def assert_installed_startup(witness: dict, pid: int, python: Path) -> None:
    assert witness["pid"] == pid
    assert witness["prefix"] == str(python.parent.parent)
    assert witness["executable"] == str(python.resolve())
    assert witness["versions"]["mcp"] == witness["versions"]["mcp-types"] == "2.3.0"
    assert witness["workers"] == 2 and witness["memory_bytes"] == 512 * 1024 * 1024
    for module in ("project", "sdk", "types"):
        assert Path(witness["modules"][module]).is_relative_to(python.parent.parent)


def relay(entrypoint: str, trace: Path, cwd: Path) -> None:
    """Proxy bytes unchanged and record correlated metadata from the installed child."""
    audit = cwd / "correlation.jsonl"
    capture = audit.exists()
    tasks_phase = os.environ.get("MCP_TASKS_RELAY") == "1"
    command = [entrypoint, "stdio"]
    if os.environ.get("MCP_TASKS_SAFE_FAULT_FIXTURE") == "1":
        bootstrap = inspect.getsource(safe_fault_backend)
        bootstrap += f"\nsafe_fault_backend({entrypoint!r}, {SAFE_FAULT!r})\n"
        command = [str(Path(entrypoint).with_name("python")), "-I", "-c", bootstrap]
    with (
        subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
        ) as child,
        trace.open("a") as stream,
    ):
        guard = threading.Lock()
        pending = {}
        task_aliases = {}
        sequence = 0
        release_cancel = threading.Event()
        race_task = None

        def record(row: dict) -> None:
            if capture:
                with audit.open("a") as events:
                    events.write(json.dumps(row) + "\n")

        def ingress() -> None:
            nonlocal sequence, race_task
            try:
                for line in sys.stdin.buffer:
                    message = json.loads(line)
                    method = message.get("method")
                    barrier = False
                    if "id" in message and method in KNOWN_METHODS:
                        params = message.get("params", {})
                        name = params.get("name")
                        operation = name if name in (*CATALOG, MISSING) else None
                        with guard:
                            sequence += 1
                            pending[message["id"]] = (method, operation, sequence)
                            task_id = params.get("taskId")
                            barrier = method == "tasks/cancel" and (cwd / "race-armed").exists()
                            if barrier:
                                race_task = task_id
                                (cwd / "race-armed").unlink()
                            record(
                                {
                                    "event": "ingress",
                                    "request": sequence,
                                    "method": method,
                                    "tool": operation,
                                    "task_mode": "task" in params,
                                    "task_origin": task_aliases.get(task_id),
                                    "barrier": barrier,
                                    **(
                                        {"task_sha256": task_id_digest(task_id)}
                                        if tasks_phase
                                        else {}
                                    ),
                                }
                            )
                    if barrier and not release_cancel.wait(20):
                        child.terminate()
                        return
                    child.stdin.write(line)
                    child.stdin.flush()
            finally:
                child.stdin.close()

        if capture:

            def witness_stderr() -> None:
                for line in child.stderr:
                    if line.startswith(b"MCP_PROTOCOL_STARTUP "):
                        witness = json.loads(line.partition(b" ")[2])
                        assert_installed_startup(
                            witness, child.pid, Path(entrypoint).with_name("python")
                        )
                        with guard:
                            startup = {"event": "installed_startup_verified"}
                            if os.environ.get("MCP_TASKS_RELAY") == "1":
                                startup.update(
                                    {
                                        "workers": witness["workers"],
                                        "memory_bytes": witness["memory_bytes"],
                                        "python": witness["python"],
                                        "mcp": witness["versions"]["mcp"],
                                        "mcp_types": witness["versions"]["mcp-types"],
                                    }
                                )
                            record(startup)

            threading.Thread(target=witness_stderr, daemon=True).start()
        reader = threading.Thread(target=ingress, daemon=True)
        reader.start()
        for line in child.stdout:
            message = json.loads(line)
            with guard:
                notification = message.get("params", {})
                if (
                    race_task is not None
                    and message.get("method") == "notifications/tasks/status"
                    and notification.get("taskId") == race_task
                    and notification.get("status") == "completed"
                ):
                    record({"event": "completion_barrier", "task_origin": task_aliases[race_task]})
                    release_cancel.set()
                request = pending.pop(message.get("id"), None)
                if request is not None:
                    task = message.get("result", {}).get("task", {})
                    if task_id := task.get("taskId"):
                        task_aliases.setdefault(task_id, request[2])
                    record(
                        {
                            "event": "egress",
                            "request": request[2],
                            **reply_shape(message),
                            **task_shape(message),
                            **(tasks_reply_identity(message) if tasks_phase else {}),
                            **(
                                {"safe_fault_sha256": projection_digest(message["error"])}
                                if tasks_phase
                                and message.get("error", {}).get("message") == SAFE_FAULT["message"]
                                else {}
                            ),
                        }
                    )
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
        self.child.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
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
async def open_wire(argv: list[str], cwd: Path, env: dict, *, install: dict | None = None):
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
            assert_installed_startup(witness, child.pid, Path(install["python"]))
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
    supplement: bool = False,
    correlate: bool = False,
    capacity_only: bool = False,
    after_tasks: bool = False,
    install: dict | None = None,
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
    (root / "mcp_server.log").symlink_to(os.devnull)
    if task_fixture:
        prepare(root, str(entrypoint), comparator=after_tasks)
        subprocess.run(
            [str(entrypoint), "repository", "sync", "--force-full"],
            cwd=root / "fixture",
            env=env,
            check=True,
            timeout=120,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    for folder in ("locks", "project") if task_fixture else ("home", "locks", "project"):
        (root / folder).mkdir(mode=0o700)
    config = root / "project" / ".mcp.json"
    gateway_log = config.parent / ".pmcp" / "logs" / "gateway.log"
    gateway_log.parent.mkdir(mode=0o700, parents=True)
    gateway_log.symlink_to(os.devnull)
    policy = root / "policy.json"
    trace = root / "trace.jsonl"
    trace.touch(mode=0o600, exist_ok=False)
    audit = root / "correlation.jsonl"
    capture = supplement or correlate
    if capture:
        audit.touch(mode=0o600, exist_ok=False)
    backend_env = dict(env)
    shim = root / "task-git-fixture"
    armed = root / "writer-armed"
    parked = root / "writer-parked"
    released = root / "writer-release"
    if after_tasks and not capacity_only:
        git = shutil.which("git")
        assert git is not None
        shim.mkdir(mode=0o700)
        # Interpose only the final source check, after the actual staged
        # scoped mutation and before publication. Other Git calls are unchanged.
        (shim / "git").write_text(
            "#!/bin/sh\nset -eu\n"
            f"if [ \"$*\" = 'diff --quiet --no-ext-diff HEAD --' ] "
            f"&& [ -f {shlex.quote(str(armed))} ] && [ -f .reindex-state ]; then\n"
            f"  rm {shlex.quote(str(armed))}\n"
            f"  touch {shlex.quote(str(parked))}\n"
            "  n=0\n"
            f"  until [ -f {shlex.quote(str(released))} ]; do\n"
            '    n=$((n + 1)); [ "$n" -lt 300 ] || exit 124; sleep .05\n'
            "  done\nfi\n"
            f'exec {shlex.quote(git)} "$@"\n'
        )
        (shim / "git").chmod(0o700)
        backend_env["PATH"] = str(shim) + os.pathsep + backend_env["PATH"]
    if after_tasks:
        backend_env["MCP_TASKS_RELAY"] = "1"
    if after_tasks and secret is not None:
        backend_env["MCP_TASKS_SAFE_FAULT_FIXTURE"] = "1"
    if capture:
        backend_env["MCP_PROTOCOL_STARTUP_WITNESS"] = "1"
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

    def events() -> list[dict]:
        return [json.loads(line) for line in audit.read_text().splitlines()]

    correlated = {}
    async with open_wire(argv, config.parent, env) as wire:
        gateway_protocol = await wire.initialize()
        assert gateway_protocol == PROTOCOL
        tools = await wire.call("tools/list")
        assert WRAPPERS <= {tool["name"] for tool in tools["result"]["tools"]}
        observations = {}

        async def observe(case: str, wrapper: str, args: dict) -> dict:
            offset = len(frames())
            audit_offset = len(events()) if capture else 0
            try:
                reply = await wire.call("tools/call", {"name": wrapper, "arguments": args})
            except TimeoutError:
                if after_tasks and case == "readmitted_start":
                    publish(
                        root.parent.parent / f"tasks-readmission-{root.name}-timeout.json",
                        {
                            "checkpoint": "after-tasks",
                            "gateway_request": wire.sequence,
                            "events": events()[audit_offset:],
                            "reply_deadline_elapsed": True,
                        },
                    )
                raise
            payload = tool_text(reply["result"]) if "result" in reply else {}
            after = frames()[offset:]
            observations[case] = {
                "wrapper": wrapper,
                "ok": payload.get("ok") is True,
                "envelope": reply_shape(reply),
                "backend": after,
            }
            if capture:
                call_events = [
                    row
                    for row in events()[audit_offset:]
                    if row["event"] != "installed_startup_verified"
                ]
                ingress = [row for row in call_events if row["event"] == "ingress"]
                egress = [row for row in call_events if row["event"] == "egress"]
                assert {row["request"] for row in ingress} == {row["request"] for row in egress}
                assert len(ingress) == len(egress) == len(after)
                correlated[case] = {
                    "gateway_request": wire.sequence,
                    "disposition": "forwarded" if ingress else "local",
                    "gateway": task_shape({"result": payload}),
                    "usable_result": bool(payload.get("result")),
                    "events": call_events,
                    **(
                        {
                            "client_task_sha256": task_id_digest(
                                (payload.get("task") or {}).get("task_id")
                            ),
                            "client_reindex_failed": is_reindex_failure(payload.get("result")),
                        }
                        if after_tasks
                        else {}
                    ),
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
        described = await observe(
            "describe", "gateway.describe", {"tool_id": args("list_plugins")["tool_id"]}
        )
        if supplement:
            assert described["invoke_template"]["tool_id"] == args("list_plugins")["tool_id"]
        if secret is not None:
            await observe("locked", "gateway.tasks_list", {"server_name": SERVER})
            await observe("wrong_secret", "gateway.invoke", args("handshake", {"secret": "wrong"}))
            await observe("still_locked", "gateway.tasks_list", {"server_name": SERVER})
            if supplement or after_tasks:
                for operation in ("get", "result", "cancel"):
                    await observe(
                        f"locked_unknown_{operation}",
                        f"gateway.tasks_{operation}",
                        {"server_name": SERVER, "task_id": "missing-task"},
                    )
            await observe("authorized", "gateway.invoke", args("handshake", {"secret": secret}))
        ordinary = await observe("ordinary", "gateway.invoke", args("list_plugins"))
        assert ordinary["ok"] is True and ordinary["result"]
        [forwarded] = observations["ordinary"]["backend"]
        assert forwarded["method"] == "tools/call" and forwarded["tool"] == "list_plugins"
        assert forwarded["rpc_code"] is None and forwarded["tool_error"] is False
        missing = await observe("unknown_tool", "gateway.invoke", args(MISSING))
        assert missing["ok"] is False and observations["unknown_tool"]["backend"] == []
        await observe("invalid_args", "gateway.invoke", args("search_code"))
        await observe(
            "forbidden_task",
            "gateway.invoke",
            args("list_plugins", task={"ttl": 60000}),
        )
        if after_tasks:
            for name, arguments in (
                ("get_status", {}),
                ("search_code", {"query": "fixture"}),
                ("symbol_lookup", {"symbol": "fixture"}),
                ("summarize_sample", {}),
                ("handshake", {"secret": secret or "fixture"}),
            ):
                await observe(
                    f"forbidden_{name}",
                    "gateway.invoke",
                    args(name, arguments, task={"ttl": 60000}),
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
            import fcntl

            source = root / "fixture" / "smoke.py"

            async def submit(label: str, path: Path) -> dict:
                created = await observe(
                    f"{label}_start",
                    "gateway.invoke",
                    args("reindex", {"path": str(path)}, task={"ttl": 120000}),
                )
                if not created.get("ok") or created.get("task") is None:
                    if supplement:
                        publish(
                            root.parent.parent / "pmcp-admission-diagnostic.json",
                            {
                                "case": label,
                                "observation": observations[f"{label}_start"],
                                "correlation": correlated[f"{label}_start"],
                            },
                        )
                    if after_tasks and label == "readmitted":
                        from mcp_server.health.repository_readiness import ReadinessClassifier
                        from mcp_server.storage.repository_registry import RepositoryRegistry

                        state = ReadinessClassifier.classify_path(
                            RepositoryRegistry(root / "registry.json"), source.parent
                        )
                        publish(
                            root.parent.parent / f"tasks-readmission-{root.name}-refused.json",
                            {
                                "checkpoint": "after-tasks",
                                "readiness": state.state.value,
                                "observation": observations[f"{label}_start"],
                                "correlation": correlated[f"{label}_start"],
                            },
                        )
                    raise AssertionError("expected a new reindex task")
                assert created["task"]["status"] == "working"
                return {"server_name": SERVER, "task_id": created["task"]["task_id"]}

            async def finish(label: str, task: dict, status: str) -> None:
                retrieved = await observe(f"{label}_result", "gateway.tasks_result", task)
                terminal = await observe(f"{label}_terminal", "gateway.tasks_get", task)
                assert terminal["ok"] and terminal["task"]["status"] == status
                assert any(
                    frame["method"] == "tasks/result"
                    for frame in observations[f"{label}_result"]["backend"]
                )
                if status == "completed":
                    assert retrieved["ok"] and retrieved["result"]

            writer_lock = source.parent / ".mcp-index" / "writer.lock"

            async def lifecycle() -> None:
                normal = await submit("normal", source)
                await finish("normal", normal, "completed")
                await observe("terminal_cancel", "gateway.tasks_cancel", normal)
                assert observations["terminal_cancel"]["backend"] == []

                with writer_lock.open("rb") as hold:
                    fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    failed = await submit("failed", source)
                    await finish("failed", failed, "failed")

                with writer_lock.open("rb") as hold:
                    fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    active = await submit("active", source)
                    working = await observe("active_working", "gateway.tasks_get", active)
                    assert working["ok"] and working["task"]["status"] == "working"
                    await observe("active_cancel", "gateway.tasks_cancel", active)
                    assert any(
                        frame["method"] == "tasks/cancel"
                        for frame in observations["active_cancel"]["backend"]
                    )
                    # This inherited active control allows a worker poll before release.
                    await asyncio.sleep(0.15)
                await finish("active", active, "cancelled")

            if capacity_only:
                # A real unmodified registry. The lock keeps work from completing
                # during admission; the retained minimum TTL also protects failures.
                held_at = time.monotonic()
                with writer_lock.open("rb") as hold:
                    fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    tasks = [await submit(f"fill_{i:03}", source) for i in range(TASK_LIMIT)]
                    assert len({task["task_id"] for task in tasks}) == TASK_LIMIT
                    refusal = await observe(
                        "capacity",
                        "gateway.invoke",
                        args("reindex", {"path": str(source)}, task={"ttl": 120000}),
                    )
                    for label, task in (("first", tasks[0]), ("last", tasks[-1])):
                        observed = await observe(
                            f"capacity_{label}_working", "gateway.tasks_get", task
                        )
                        assert observed["task"]["status"] == "working"
                    await observe(
                        "summary_at_capacity",
                        "gateway.invoke",
                        args(
                            "write_summaries",
                            {"repository": str(source.parent)},
                            task={"ttl": 120000},
                        ),
                    )
                    assert time.monotonic() - held_at < 30
                [request, response] = correlated["capacity"]["events"]
                assert request["tool"] == "reindex" and request["task_mode"]
                assert response["capacity"] and response["retry"]
                assert response["task_status"] is None and refusal.get("task") is None
                [summary_request, summary] = correlated["summary_at_capacity"]["events"]
                assert summary_request["tool"] == "write_summaries" and summary_request["task_mode"]
                assert summary["summary_unavailable"] and summary["tool_error"] is True
                assert not summary["capacity"] and summary["task_status"] is None
            if supplement and not capacity_only:
                with writer_lock.open("rb") as hold:
                    fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    checkpoint_path = source.parent / ".reindex-state"
                    checkpoint_path.unlink(missing_ok=True)
                    raced = await submit("race", source)
                    async with asyncio.timeout(5):
                        while not checkpoint_path.is_file():
                            await asyncio.sleep(0.01)
                    working = await observe("race_working", "gateway.tasks_get", raced)
                    assert working["task"]["status"] == "working"
                    (root / "race-armed").touch(mode=0o600, exist_ok=False)
                    cancelling = asyncio.create_task(
                        observe("race_cancel", "gateway.tasks_cancel", raced)
                    )
                    try:
                        async with asyncio.timeout(5):
                            while not any(event.get("barrier") for event in events()):
                                await asyncio.sleep(0.01)
                        assert not cancelling.done()
                    finally:
                        fcntl.flock(hold, fcntl.LOCK_UN)
                        cancellation = await cancelling
                assert not cancellation["ok"]
                ingress, completion, egress = correlated["race_cancel"]["events"]
                assert ingress["barrier"] and ingress["method"] == "tasks/cancel"
                assert completion["event"] == "completion_barrier"
                assert ingress["task_origin"] == completion["task_origin"]
                assert egress["terminal_cancel_refused"]
                correlated["race_cancel"]["worker_checkpoint_witnessed"] = True
                await finish("race", raced, "completed")

                summary_args = args(
                    "write_summaries", {"repository": str(source.parent)}, task={"ttl": 120000}
                )
                await observe("summary_task_refusal", "gateway.invoke", summary_args)
                [summary_request, summary] = correlated["summary_task_refusal"]["events"]
                assert summary_request["tool"] == "write_summaries" and summary_request["task_mode"]
                assert summary["summary_unavailable"] and summary["tool_error"] is True
                assert summary["task_status"] is None
            if after_tasks and not capacity_only:
                from mcp_server.health.repository_readiness import ReadinessClassifier
                from mcp_server.storage.repository_registry import RepositoryRegistry
                from tests.test_mcptasks_reindex import _probe_writer_lock

                def ready_generation() -> str:
                    registry = RepositoryRegistry(root / "registry.json")
                    readiness = ReadinessClassifier.classify_path(registry, source.parent)
                    assert readiness.ready
                    entry = registry.get(readiness.repository_id)
                    assert entry is not None and entry.index_generation
                    return entry.index_generation

                initial = await asyncio.to_thread(ready_generation)
                armed.touch(mode=0o600)
                active = await submit("active", source)
                try:
                    async with asyncio.timeout(8):
                        while not parked.is_file():
                            await asyncio.sleep(0.02)
                    assert await asyncio.to_thread(_probe_writer_lock, source.parent) == "busy"
                    cancelled = await observe("active_cancel", "gateway.tasks_cancel", active)
                    assert cancelled["ok"] and cancelled["task"]["status"] == "cancelled"
                    public = await observe("active_before_release", "gateway.tasks_get", active)
                    assert public["ok"] and public["task"]["status"] == "cancelled"
                    assert await asyncio.to_thread(_probe_writer_lock, source.parent) == "busy"
                finally:
                    released.touch(mode=0o600)
                await finish("active", active, "cancelled")
                assert correlated["active_result"]["usable_result"]
                assert await asyncio.to_thread(_probe_writer_lock, source.parent) == "acquired"
                published_generation = await asyncio.to_thread(ready_generation)
                assert published_generation != initial
                followup = source.parent / "outside.py"
                next_task = await submit("readmitted", followup)
                assert next_task != active
                retrieved = await observe("readmitted_result", "gateway.tasks_result", next_task)
                assert retrieved["ok"] and str(followup) in json.dumps(retrieved["result"])
                terminal = await observe("readmitted_terminal", "gateway.tasks_get", next_task)
                assert terminal["ok"] and terminal["task"]["status"] == "completed"
                await observe("terminal_cancel", "gateway.tasks_cancel", next_task)
                assert not observations["terminal_cancel"]["backend"]
                if secret is not None:
                    with writer_lock.open("rb") as hold:
                        fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        failed = await submit("failed", followup)
                        await finish("failed", failed, "failed")
                    failure, *_ = observations["failed_result"]["backend"]
                    assert failure["method"] == "tasks/result"
                    assert failure["rpc_code"] is None and failure["tool_error"] is True
                    assert correlated["failed_result"]["usable_result"]
                    assert correlated["failed_result"]["client_reindex_failed"]
                    assert observations["failed_result"]["ok"] is True

                    marker = root / "safe-fault-armed"
                    marker.touch(mode=0o600, exist_ok=False)
                    safe_task = await submit("safe_fault", followup)
                    async with asyncio.timeout(8):
                        while True:
                            settled = await observe(
                                "safe_fault_settled", "gateway.tasks_get", safe_task
                            )
                            if settled["task"]["status"] == "failed":
                                break
                            await asyncio.sleep(0.02)
                    assert not marker.exists()
                    safe_reply = await observe(
                        "safe_fault_result", "gateway.tasks_result", safe_task
                    )
                    assert safe_reply["ok"] is False and not safe_reply.get("result")
                    assert any(SAFE_FAULT["message"] in error for error in safe_reply["errors"])
                    safe_events = correlated["safe_fault_result"]["events"]
                    assert safe_events[1]["safe_fault_sha256"] == projection_digest(SAFE_FAULT)
                    correlated["safe_fault_result"]["gateway_safe_message"] = True

                    parked.unlink()
                    released.unlink()
                    armed.touch(mode=0o600)
                    raced = await submit("race", source)
                    try:
                        async with asyncio.timeout(8):
                            while not parked.is_file():
                                await asyncio.sleep(0.02)
                        assert await asyncio.to_thread(_probe_writer_lock, source.parent) == "busy"
                        (root / "race-armed").touch(mode=0o600, exist_ok=False)
                        cancelling = asyncio.create_task(
                            observe("race_cancel", "gateway.tasks_cancel", raced)
                        )
                        try:
                            async with asyncio.timeout(5):
                                while not any(event.get("barrier") for event in events()):
                                    await asyncio.sleep(0.01)
                            assert not cancelling.done()
                        finally:
                            released.touch(mode=0o600, exist_ok=True)
                            cancellation = await cancelling
                    finally:
                        released.touch(mode=0o600, exist_ok=True)
                    assert cancellation["ok"] is False
                    ingress, completed, denied = correlated["race_cancel"]["events"]
                    assert ingress["barrier"] and completed["event"] == "completion_barrier"
                    assert ingress["task_origin"] == completed["task_origin"]
                    assert denied["rpc_code"] == -32602 and denied["terminal_cancel_refused"]
                    correlated["race_cancel"]["worker_checkpoint_witnessed"] = True
                    await finish("race", raced, "completed")
                    assert await asyncio.to_thread(_probe_writer_lock, source.parent) == "acquired"
                correlated["readmission_storage"] = {
                    "writer_held_after_cancel": True,
                    "fence_reacquired": True,
                    "ready_before_readmission": True,
                    "generation_changed": True,
                    "distinct_scoped_result": True,
                }
            elif not capacity_only:
                await lifecycle()
        later = await observe("later", "gateway.invoke", args("list_plugins"))
        assert later["ok"] is True
        startup = [frame["protocol"] for frame in frames() if frame["method"] == "initialize"]
        assert startup and set(startup) == {PROTOCOL}
    async with open_wire([str(entrypoint), "stdio"], root, backend_env, install=install) as direct:
        assert await direct.initialize() == PROTOCOL
        direct_task_controls = {}
        if secret is not None:
            if after_tasks:
                for method in ("get", "result", "list", "cancel"):
                    params = {} if method == "list" else {"taskId": "fixture-missing"}
                    response = await direct.call(f"tasks/{method}", params)
                    assert response["error"] == {
                        "code": -32600,
                        "message": "Handshake required",
                        "data": {"code": "handshake_required"},
                    }
                    direct_task_controls[f"locked_{method}"] = reply_shape(response)
                response = await direct.call(
                    "tools/call",
                    {
                        "name": "handshake",
                        "arguments": {"secret": secret},
                        "task": {},
                    },
                )
                assert response["error"]["code"] == -32601
                direct_task_controls["forbidden_handshake"] = reply_shape(response)
            await direct.call("tools/call", {"name": "handshake", "arguments": {"secret": secret}})
        if after_tasks:
            for tool, arguments in (
                ("symbol_lookup", {"symbol": "fixture"}),
                ("search_code", {"query": "fixture"}),
                ("get_status", {}),
                ("list_plugins", {}),
                ("summarize_sample", {}),
            ):
                response = await direct.call(
                    "tools/call",
                    {
                        "name": tool,
                        "arguments": arguments,
                        "task": {},
                    },
                )
                assert response["error"]["code"] == -32601
                direct_task_controls[f"forbidden_{tool}"] = reply_shape(response)
            for method in ("get", "result", "list", "cancel"):
                params = (
                    {"cursor": "fixture-missing"}
                    if method == "list"
                    else {"taskId": "fixture-missing"}
                )
                response = await direct.call(f"tasks/{method}", params)
                assert response["error"]["code"] == -32602
                direct_task_controls[f"invalid_{method}"] = reply_shape(response)
            if secret is not None and not capacity_only:
                admitted = await direct.call(
                    "tools/call",
                    {
                        "name": "reindex",
                        "arguments": {"path": str(source)},
                        "task": {},
                    },
                )
                params = {"taskId": admitted["result"]["task"]["taskId"]}
                settled = await direct.call("tasks/result", params)
                assert settled["result"]["isError"] is False
                visible = await direct.call("tasks/get", params)
                assert visible["result"]["status"] == "completed"
                denied = await direct.call("tasks/cancel", params)
                assert denied["error"]["code"] == -32602
                direct_task_controls["completion_first_cancel"] = reply_shape(denied)
                with writer_lock.open("rb") as hold:
                    fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    call = {"name": "reindex", "arguments": {"path": str(source)}}
                    ordinary = await direct.call("tools/call", call)
                    admission = await direct.call("tools/call", {**call, "task": {}})
                    task_id = admission["result"]["task"]["taskId"]
                    retrieval = await direct.call("tasks/result", {"taskId": task_id})
                    terminal = await direct.call("tasks/get", {"taskId": task_id})
                retrieved = dict(retrieval["result"])
                related = retrieved.pop("_meta")["io.modelcontextprotocol/related-task"]
                assert related == {"taskId": task_id}
                assert terminal["result"]["taskId"] == task_id
                assert retrieved == ordinary["result"] and retrieved["isError"] is True
                error = retrieved["structuredContent"]
                assert error["code"] == "reindex_failed" and error["mutation_performed"] is False
                assert terminal["result"]["status"] == "failed"
                paired_file_failure = {
                    "requests": [
                        reply["id"] for reply in (ordinary, admission, retrieval, terminal)
                    ],
                    "error_code": error["code"],
                    "mutation_performed": error["mutation_performed"],
                    "related_task": related["taskId"] == terminal["result"]["taskId"],
                    "terminal": terminal["result"]["status"],
                    "paths_match": error["path"] == str(source),
                }

        unknown_tool = await direct.call("tools/call", {"name": MISSING, "arguments": {}})
        unknown_method = await direct.call("tools/receipt_missing")
        direct_unknown = reply_shape(unknown_tool)
        direct_method = reply_shape(unknown_method)
        if direct_unknown["rpc_code"] == -32602:
            assert unknown_tool["error"]["data"] == {"available_tools": list(CATALOG)}
        assert direct_method["rpc_code"] == -32601
    if after_tasks and secret is not None:
        async with open_wire(
            [str(entrypoint), "stdio"], root, backend_env, install=install
        ) as july:
            discovery = await july.call("server/discover", MODERN_META)
            assert discovery["result"]["supportedVersions"] == ["2026-07-28"]
            assert "tasks" not in discovery["result"]["capabilities"]
            for method in ("get", "result", "list", "cancel"):
                params = dict(MODERN_META)
                if method != "list":
                    params["taskId"] = "fixture-missing"
                reply = await july.call(f"tasks/{method}", params)
                assert reply["error"]["code"] == -32601 and "result" not in reply
                direct_task_controls[f"july_{method}"] = reply_shape(reply)
    response = {
        "gateway_protocol": gateway_protocol,
        "backend_protocol": startup[0],
        "cases": observations,
        "direct_unknown_tool": direct_unknown,
        "direct_unknown_method": direct_method,
    }
    if capture:
        response["correlation"] = correlated
        assert sum(row["event"] == "installed_startup_verified" for row in events()) == 1
        response["installed_startup_verified"] = True
    if after_tasks:
        response["direct_task_controls"] = direct_task_controls
        if secret is not None:
            response["safe_fault_fixture"] = {
                "kind": "test_side_injected_installed_worker",
                "source_sha256": digest(Path(__file__)),
                "error_sha256": projection_digest(SAFE_FAULT),
            }
            response["paired_file_failure"] = paired_file_failure
        [startup_observation] = [
            row for row in events() if row["event"] == "installed_startup_verified"
        ]
        response["startup"] = startup_observation
    if supplement:
        controls = CONTROL_OUTCOMES
        if secret is not None:
            controls = controls | GATED_OUTCOMES | PREAUTH_TASK_OUTCOMES
            assert correlated["wrong_secret"]["gateway"]["handshake_required"]
            assert not correlated["authorized"]["gateway"]["handshake_required"]
        for case, (ok, expected) in controls.items():
            observed = observations[case]
            assert observed["ok"] is ok, case
            assert observed["envelope"] == {
                "rpc_code": None,
                "tool_error": False,
                "protocol": None,
            }, case
            assert [
                tuple(frame[field] for field in ("method", "tool", "rpc_code", "tool_error"))
                for frame in observed["backend"]
            ] == expected, case
        if not capacity_only:
            direct_eras = {}
            for era in ERAS:
                async with open_wire(
                    [str(entrypoint), "stdio"], root, backend_env, install=install
                ) as direct:
                    modern = era == ERAS[-1]
                    meta = MODERN_META if modern else {}
                    if modern:
                        discovery = await direct.call("server/discover", meta)
                        assert discovery["result"]["supportedVersions"] == [era]
                        assert "tasks" not in discovery["result"]["capabilities"]
                    else:
                        assert await direct.initialize(era) == era
                    invalid_params = {**meta, "name": "search_code", "arguments": {}}
                    unauthenticated = await direct.call("tools/call", invalid_params)
                    tasks_before_auth = await direct.call("tasks/list", meta)
                    if secret is not None:
                        await direct.call(
                            "tools/call",
                            {
                                **meta,
                                "name": "handshake",
                                "arguments": {"secret": secret},
                            },
                        )
                    invalid = await direct.call("tools/call", invalid_params)
                    assert reply_shape(invalid)["tool_error"] is True
                    assert task_shape(invalid)["invalid_query_required"]
                    assert reply_shape(tasks_before_auth)["rpc_code"] == (
                        -32601 if modern else None
                    )
                    direct_eras[era] = {
                        "invalid_args_before_handshake": {
                            **reply_shape(unauthenticated),
                            **task_shape(unauthenticated),
                        },
                        "invalid_args": {**reply_shape(invalid), **task_shape(invalid)},
                        "tasks_list_before_handshake": reply_shape(tasks_before_auth),
                    }
            response["direct_eras"] = direct_eras
    return response


@pytest.mark.asyncio
async def test_pmcp_after_tasks_checkpoint() -> None:
    if (
        os.environ.get("MCP_PROTOCOL_PHASE") != "TASKS"
        or os.environ.get("MCP_PROTOCOL_PYTEST_INVOCATION") != "pmcp-after-tasks"
    ):
        pytest.skip("requires the admitted after-tasks replay")
    root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
    install = load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
    manifest = load(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"]))
    launcher = Path(manifest["tasks"]["gateway_executable"])
    gateway_wheel = Path(manifest["tasks"]["gateway_wheel"])
    assert digest(Path(install["wheel"])) == manifest["wheel_sha256"]
    labels = ("open", "gated", "capacity")
    sessions = {}
    start = time.monotonic_ns()
    with audited_gateway_scratch(root, "pmcp-after-tasks-", labels) as scratch:
        for label in labels:
            session_root = scratch / label
            try:
                sessions[label] = await inspect_gateway(
                    launcher,
                    Path(sys.executable),
                    Path(install["entrypoint"]),
                    session_root,
                    secrets.token_urlsafe(36) if label == "gated" else None,
                    task_fixture=True,
                    correlate=True,
                    capacity_only=label == "capacity",
                    after_tasks=True,
                    install=install,
                )
            except Exception as exc:
                trace = session_root / "correlation.jsonl"
                events = (
                    [json.loads(line) for line in trace.read_text().splitlines()]
                    if trace.exists()
                    else []
                )
                publish(
                    root / f"tasks-pmcp-{label}-failure.json",
                    {
                        "checkpoint": "after-tasks",
                        "exception": type(exc).__name__,
                        "fixture_lines": [
                            frame.lineno
                            for frame in traceback.extract_tb(exc.__traceback__)
                            if Path(frame.filename) == Path(__file__).resolve()
                        ],
                        "events": events,
                    },
                )
                raise
            finally:
                for file in (
                    "task-git-fixture/git",
                    "writer-armed",
                    "writer-parked",
                    "writer-release",
                ):
                    (session_root / file).unlink(missing_ok=True)
    payload = {
        "schema": "mcp_protocol_pmcp_after_tasks.v2",
        "checkpoint": "after-tasks",
        "manifest_sha256": digest(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"])),
        "source_revision": install["source_revision"],
        "wheel_sha256": install["wheel_sha256"],
        "gateway_wheel_sha256": digest(gateway_wheel),
        "gateway_entrypoint_sha256": digest(launcher),
        "gateway_dependencies_sha256": pmcp_dependency_digest(launcher, gateway_wheel),
        "elapsed_ns": time.monotonic_ns() - start,
        "sessions": sessions,
    }
    payload["projection_sha256"] = projection_digest(payload)
    publish(root / "pmcp-after-tasks.json", payload)


@pytest.mark.asyncio
async def test_pmcp_task_lifecycle_checkpoint() -> None:
    if os.environ.get("MCP_TOOLS_PMCP_SUPPLEMENT") == "1":
        await collect_pmcp_capacity_and_race_supplement()
        return
    if os.environ.get("MCP_TOOLS_TASK_CHECKPOINT") != "1":
        pytest.skip("requires the separate hosted task lifecycle fixture")
    root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
    install_root = Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"])
    installation = load(install_root / "install.json")
    launcher = Path(os.environ["MCP_TOOLS_PMCP"])
    checkpoint = os.environ["MCP_PROTOCOL_CHECKPOINT"]
    assert checkpoint in {"before", "after-tools"}
    assert digest(Path(installation["wheel"])) == installation["wheel_sha256"]
    with audited_gateway_scratch(root, "pmcp-task-fixture-", ("gated",)) as scratch:
        session = await inspect_gateway(
            launcher,
            Path(sys.executable),
            Path(installation["entrypoint"]),
            scratch / "gated",
            secrets.token_urlsafe(36),
            task_fixture=True,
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


async def collect_pmcp_capacity_and_race_supplement() -> None:
    root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
    install = load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
    launcher = Path(os.environ["MCP_TOOLS_PMCP"])
    checkpoint = os.environ["MCP_PROTOCOL_CHECKPOINT"]
    assert checkpoint in {"before", "after-tools"}
    assert digest(Path(install["wheel"])) == install["wheel_sha256"]
    assert digest(Path(install["entrypoint"])) == install["entrypoint_sha256"]
    pmcp_wheel = Path(os.environ["MCP_TOOLS_GATEWAY_WHEEL"])
    assert digest(pmcp_wheel) == os.environ["MCP_TOOLS_PMCP_WHEEL_SHA256"]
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
    labels = ("open-lifecycle", "open-capacity", "gated-lifecycle", "gated-capacity")
    with audited_gateway_scratch(root, "pmcp-supplement-", labels) as scratch:
        for label, secret in (("open", None), ("gated", secrets.token_urlsafe(36))):
            for scenario in ("lifecycle", "capacity"):
                sessions[f"{label}_{scenario}"] = await inspect_gateway(
                    launcher,
                    Path(sys.executable),
                    Path(install["entrypoint"]),
                    scratch / f"{label}-{scenario}",
                    secret,
                    task_fixture=True,
                    supplement=True,
                    capacity_only=scenario == "capacity",
                    install=install,
                )
    payload = {
        "schema": "mcp_protocol_pmcp_supplement.v1",
        "checkpoint": checkpoint,
        "kind": (
            "retrospective_baseline_wheel_replay" if checkpoint == "before" else "candidate_replay"
        ),
        "nonce": secrets.token_hex(16),
        "owner": os.getuid(),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "source_revision": install["source_revision"],
        "lock_sha256": install["lock_sha256"],
        "wheel_sha256": install["wheel_sha256"],
        "gateway_wheel_sha256": digest(pmcp_wheel),
        "gateway_entrypoint_sha256": digest(launcher),
        "gateway_dependencies_sha256": os.environ["MCP_TOOLS_PMCP_DEPENDENCIES_SHA256"],
        "gateway_config_sha256": projection_digest(
            {
                "backend": SERVER,
                "allowlist": [SERVER, f"{SERVER}::*"],
                "transport": "stdio",
                "spawn_concurrency": 1,
                "session_policies": ["open", "gated"],
                "plugin_workers": 2,
                "plugin_memory_mb": 512,
            }
        ),
        "fixture_sha256": projection_digest(
            {
                "backend": SERVER,
                "task_limit": TASK_LIMIT,
                "eras": ERAS,
                "task_ttl_ms": 120000,
                "writer_barrier": "flock",
                "source": SOURCE,
            }
        ),
        "original_before_sha256": os.environ["MCP_TOOLS_ORIGINAL_BEFORE_SHA256"],
        "collector_revision": os.environ["MCP_TOOLS_COLLECTOR_REVISION"],
        "elapsed_ns": time.monotonic_ns() - started,
        "sessions": sessions,
    }
    payload["projection_sha256"] = projection_digest(payload)
    publish(root / f"pmcp-supplement-{checkpoint}.json", payload)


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
    correlated = checkpoint == "after-tools"
    with audited_gateway_scratch(root, "pmcp-fixture-", ("open", "gated")) as scratch:
        for label, secret in (("open", None), ("gated", secrets.token_urlsafe(36))):
            sessions[label] = await inspect_gateway(
                launcher,
                Path(sys.executable),
                entrypoint,
                scratch / label,
                secret,
                correlate=correlated,
                install=installation if correlated else None,
            )
            unknown = sessions[label]["direct_unknown_tool"]
            if checkpoint == "before":
                assert unknown["rpc_code"] is None and unknown["tool_error"] is True
            else:
                assert unknown["rpc_code"] == -32602 and unknown["tool_error"] is None
    payload = {
        "schema": "mcp_protocol_pmcp.v2" if correlated else "mcp_protocol_pmcp.v1",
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
    if correlated:
        payload["gateway_dependencies_sha256"] = pmcp_dependency_digest(
            launcher,
            Path(os.environ["MCP_TOOLS_GATEWAY_WHEEL"]),
        )
    payload["projection_sha256"] = projection_digest(payload)
    publish(root / f"pmcp-{checkpoint}.json", payload)


if __name__ == "__main__":
    assert len(sys.argv) == 5 and sys.argv[1] == "--relay"
    relay(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
