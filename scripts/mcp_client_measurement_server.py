#!/usr/bin/env python3
"""Private, single-session STDIO launcher for instrumented July measurements."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import runpy
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch

JULY = "2026-07-28"
TICK_SECONDS = 1.0
PROJECTION = "fixture_allowlist_v1"
SERVER_INFO = "io.modelcontextprotocol/serverInfo"
PROTOCOLS = (JULY, "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
ROUTES = {"initialize", "server/discover", "tools/list", "tools/call", "ping"}
NOTIFICATIONS = {"notifications/initialized", "notifications/cancelled"}
TOOLS = {
    "get_status": {
        "name": "get_status",
        "description": "Check that the measurement fixture responds.",
        "inputSchema": {"type": "object", "additionalProperties": False},
    },
    "reindex": {
        "name": "reindex",
        "description": "Index the measurement fixture.",
        "inputSchema": {
            "type": "object",
            "properties": {"repository": {"type": "string"}},
            "required": ["repository"],
            "additionalProperties": False,
        },
    },
}


def typed_id(value: Any) -> tuple[type, str | int] | None:
    return (type(value), value) if type(value) in (str, int) else None


def call_digest(arm_key: str, request_id: tuple[type, str | int]) -> str:
    """Correlate the observed typed wire ID without retaining its raw value."""
    encoded = json.dumps(["reindex", request_id[0].__name__, request_id[1]]).encode()
    return hmac.digest(bytes.fromhex(arm_key), encoded, "sha256").hex()


def token_projection(
    arm_key: str, request_id: tuple[type, str | int], token: tuple[type, str | int] | None
) -> dict:
    """Bind a typed token to this arm and request without retaining the token."""
    digest = None
    if token is not None:
        encoded = json.dumps(
            ["progressToken", call_digest(arm_key, request_id), token[0].__name__, token[1]]
        ).encode()
        digest = hmac.digest(bytes.fromhex(arm_key), encoded, "sha256").hex()
    return {
        "token_type": token[0].__name__ if token is not None else None,
        "token_zero": token == (int, 0),
        "token_sha256": digest,
    }


class Wire:
    """Keep only outstanding correlations and bounded, normalized observations."""

    def __init__(self, *, status_only: bool = False, server_version: str | None = None) -> None:
        self.pending: dict[tuple[type, str | int], tuple[str, bool]] = {}
        self.july_discovery = False
        self.legacy = False
        self.status = False
        self.tools = {"get_status"} if status_only else set(TOOLS)
        self.identity = {"name": "code-index-mcp-fast-search", "version": server_version}

    def receive(self, line: str) -> tuple[bool, dict | None]:
        frame = json.loads(line)
        if not isinstance(frame, dict):
            return False, None
        key = typed_id(frame.get("id"))
        params = frame.get("params")
        params = params if isinstance(params, dict) else {}
        meta = params.get("_meta")
        july = (
            isinstance(meta, dict) and meta.get("io.modelcontextprotocol/protocolVersion") == JULY
        )
        method = frame.get("method")
        if type(method) is not str:
            return False, None
        if key is None:
            return method in NOTIFICATIONS, None
        if method not in ROUTES or key in self.pending or len(self.pending) >= 32:
            return False, None if key in self.pending else self.error(key[1], -32601)
        if method == "tools/call":
            name = params.get("name")
            method = name if type(name) is str and name in self.tools else "denied_tool"
        self.pending[key] = method, july
        return True, None

    @staticmethod
    def error(request_id: str | int, code: int) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": "Measurement request rejected"},
        }

    def send(self, line: str) -> dict | None:
        """Check actual correlated results in memory and build a new public frame."""
        frame = json.loads(line)
        if type(frame) is not dict or "method" in frame:
            return None
        key = typed_id(frame.get("id"))
        pending = self.pending.pop(key, None)
        if pending is None:
            return None
        method, july = pending
        if "error" in frame:
            error = frame["error"]
            code = error.get("code") if type(error) is dict else None
            safe_codes = {-32600, -32601, -32602, -32603, -32022}
            return self.error(key[1], code if type(code) is int and code in safe_codes else -32603)
        result = frame.get("result")
        if type(result) is not dict:
            return self.error(key[1], -32603)
        public = {}
        if result.get("resultType") == "complete":
            public["resultType"] = "complete"
        if type(result.get("ttlMs")) is int and result["ttlMs"] == 0:
            public["ttlMs"] = 0
        if result.get("cacheScope") == "private":
            public["cacheScope"] = "private"
        meta = result.get("_meta")
        if type(meta) is dict and meta.get(SERVER_INFO) == self.identity:
            public["_meta"] = {SERVER_INFO: self.identity}
        if method == "initialize":
            protocol = result.get("protocolVersion")
            if protocol not in PROTOCOLS:
                return self.error(key[1], -32603)
            self.legacy |= protocol != JULY
            public.update(
                protocolVersion=protocol,
                serverInfo=self.identity,
                capabilities={"tools": {"listChanged": False}},
            )
        elif method == "server/discover":
            offered = result.get("supportedVersions")
            if type(offered) is not list:
                return self.error(key[1], -32603)
            public.update(
                supportedVersions=[revision for revision in PROTOCOLS if revision in offered],
                capabilities={"tools": {"listChanged": False}},
            )
        elif method == "tools/list":
            raw_tools = result.get("tools")
            if type(raw_tools) is not list:
                return self.error(key[1], -32603)
            self.legacy |= not july
            public["tools"] = [
                TOOLS[name]
                for name in TOOLS
                if name in self.tools
                and any(type(tool) is dict and tool.get("name") == name for tool in raw_tools)
            ]
            self.july_discovery |= (
                july and "resultType" in public and TOOLS["get_status"] in public["tools"]
            )
        elif method in {*TOOLS, "denied_tool"}:
            raw_data = result.get("structuredContent")
            success = (
                method in self.tools
                and result.get("isError") is False
                and type(raw_data) is dict
                and (method != "reindex" or raw_data.get("mutation_performed") is True)
            )
            self.legacy |= success and not july
            self.status |= (
                method == "get_status"
                and july
                and self.july_discovery
                and ("resultType" in public and success)
            )
            data = {"status": "success" if success else "error"}
            if method == "reindex":
                data["mutation_performed"] = success
            public.update(
                isError=not success,
                structuredContent=data,
                content=[{"type": "text", "text": json.dumps(data)}],
            )
        return {"jsonrpc": "2.0", "id": key[1], "result": public}


@dataclass(eq=False)
class Request:
    session: object
    request_id: tuple[type, str | int]
    token: tuple[type, str | int] | None
    ordinal: int
    files: set[Path] = field(default_factory=set)
    stage: str | None = None
    published: str | None = None
    started_ns: int | None = None
    settled_ns: int | None = None
    writer_success: bool = False
    cancelled: bool = False
    updates: list[dict] = field(default_factory=list)
    last_count: int = 0
    next_send: float = 0
    pending: threading.Event = field(default_factory=threading.Event)
    next_offer: float = 0


def claim_mutation(path: Path) -> bool:
    """Reserve the arm until its private fixture is retired."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return True


class Adapter:
    def __init__(
        self, arm: str, repository: str, *, require_status: bool = False,
        status_only: bool = False, mutation_limit: int = 1,
        mutation_claim: Path | None = None,
        arm_key: str | None = None,
    ) -> None:
        self.arm = arm
        self.repository = repository
        self.require_status = require_status
        self.status_only = status_only
        self.mutation_limit = 0 if status_only else mutation_limit
        self.mutation_claim = mutation_claim
        self.arm_key = arm_key
        self.active: dict[tuple[type, str | int], Request] = {}
        self.current: ContextVar[Request | None] = ContextVar("measurement_request", default=None)
        self.loop = asyncio.get_running_loop()
        self.output: Any = None
        self.requests: list[Request] = []
        self.disconnected = False
        self.wire = Wire(status_only=status_only, server_version=version("index-it-mcp"))

    def begin(self, session: object, request_id: Any, token: Any) -> Request | None:
        key = typed_id(request_id)
        if (
            self.disconnected or key is None or key in self.active
            or len(self.requests) >= self.mutation_limit
        ):
            return None
        if self.mutation_claim is not None and not claim_mutation(self.mutation_claim):
            return None
        request = Request(session, key, typed_id(token), len(self.requests) + 1)
        self.active[key] = request
        self.requests.append(request)
        return request

    def close(self, request: Request) -> None:
        if self.active.get(request.request_id) is request:
            del self.active[request.request_id]

    def cancel(self, request_id: Any) -> None:
        request = self.active.get(typed_id(request_id))
        if request is not None:
            request.cancelled = True
            self.close(request)

    def disconnect(self) -> None:
        self.disconnected = True
        self.active.clear()

    def emit(self, request: Request, count: int) -> None:
        if (
            self.arm != "emitting"
            or self.active.get(request.request_id) is not request
            or request.token is None
            or any(
                other is not request and other.token == request.token
                for other in self.active.values()
            )
            or count <= request.last_count
            or self.loop.time() < request.next_send
            or self.output is None
        ):
            return
        writer = self.output.writer
        transport = writer.transport
        if (
            writer.is_closing()
            or transport.get_write_buffer_size() >= transport.get_write_buffer_limits()[1]
        ):
            return

        # Use the SDK's token serialization. Write on the event loop without an
        # await between the lifetime check and enqueue to the STDIO transport.
        from mcp import types

        note = types.ProgressNotification(
            params=types.ProgressNotificationParams(progress_token=request.token[1], progress=count)
        )
        frame = note.model_dump(mode="json", by_alias=True, exclude_none=True)
        sent_token = typed_id(frame["params"]["progressToken"])
        if sent_token != request.token:
            raise ValueError("measurement_token_changed")
        try:
            sent_ns = time.monotonic_ns()
            writer.write((json.dumps({"jsonrpc": "2.0", **frame}) + "\n").encode())
        except OSError:
            self.disconnect()
            return
        if self.arm_key is not None:
            request.updates.append(
                {
                    "sent_ns": sent_ns,
                    "value": count,
                    "call_sha256": call_digest(self.arm_key, request.request_id),
                    **token_projection(self.arm_key, request.request_id, sent_token),
                }
            )
        request.last_count = count
        request.next_send = self.loop.time() + TICK_SECONDS

    def offer(self, request: Request) -> None:
        """Coalesce on a single pending callback even while STDIO is blocked."""
        now = time.monotonic()
        if self.arm != "emitting" or request.pending.is_set() or now < request.next_offer:
            return
        request.next_offer = now + TICK_SECONDS
        request.pending.set()

        def deliver() -> None:
            try:
                self.emit(request, len(request.files))
            finally:
                request.pending.clear()

        self.loop.call_soon_threadsafe(deliver)

    @contextmanager
    def install(self, runner: Any) -> Iterator[None]:
        from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher

        from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
        from mcp_server.storage.git_index_manager import GitAwareIndexManager
        from mcp_server.storage.repository_registry import RepositoryRegistry

        make_handler = runner._make_call_tool_handler
        rebuild = GitAwareIndexManager._rebuild_repository_index_locked
        index = EnhancedDispatcher._index_file_with_lexical_timeout
        publish = RepositoryRegistry.publish_generation
        notification = JSONRPCDispatcher._dispatch_notification
        read_input = runner._stdio_input

        def wrap_handler(task_runtime: Any) -> Callable:
            handle = make_handler(task_runtime)

            async def observed(ctx: Any, params: Any) -> Any:
                arguments = params.arguments or {}
                if params.name == "get_status" and not arguments and params.task is None:
                    return await handle(ctx, params)
                if (
                    self.status_only
                    or (self.require_status and not self.wire.status)
                    or ctx.protocol_version != JULY
                    or params.name != "reindex"
                    or arguments != {"repository": self.repository}
                    or params.task is not None
                ):
                    return runner._tool_error_result("Operation outside measurement fixture")
                meta = (ctx.params or {}).get("_meta", {})
                token = meta.get("progressToken") if isinstance(meta, dict) else None
                request = self.begin(ctx.session, ctx.request_id, token)
                if request is None:
                    return runner._tool_error_result("Measurement request unavailable")
                scope = self.current.set(request)
                try:
                    return await handle(ctx, params)
                finally:
                    self.close(request)
                    self.current.reset(scope)

            return observed

        def observed_rebuild(manager: Any, repo_id: str, **kwargs: Any) -> Any:
            request = self.current.get()
            if request is None:
                return rebuild(manager, repo_id, **kwargs)
            request.started_ns = time.monotonic_ns()
            try:
                result = rebuild(manager, repo_id, **kwargs)
                request.writer_success = result.action == "full_index"
                return result
            finally:
                request.settled_ns = time.monotonic_ns()

        def observed_file(dispatcher: Any, ctx: Any, path: Path, *args: Any, **kwargs: Any) -> Any:
            result = index(dispatcher, ctx, path, *args, **kwargs)
            request = self.current.get()
            if request is not None and ctx.staging and result.status.value == "indexed":
                generation = ctx.registry_entry.index_generation
                relative = path.relative_to(ctx.workspace_root)
                if request.stage is None:
                    request.stage = generation
                if generation == request.stage and relative not in request.files:
                    request.files.add(relative)
                    self.offer(request)
            return result

        def observed_publish(registry: Any, *args: Any, **kwargs: Any) -> Any:
            result = publish(registry, *args, **kwargs)
            request = self.current.get()
            if request is not None:
                request.published = kwargs["generation"]
            return result

        def observed_notification(dispatcher: Any, message: Any, *args: Any) -> Any:
            result = notification(dispatcher, message, *args)
            if message.method == "notifications/cancelled":
                key = (message.params or {}).get("requestId")
                flight = dispatcher._in_flight.get(key) if typed_id(key) else None
                if flight is not None and flight.dctx.cancel_requested.is_set():
                    self.cancel(key)
            return result

        async def observed_input(reader: Any, on_eof: Callable, output: Any = None) -> Any:
            self.output = output

            def eof() -> None:
                self.disconnect()
                on_eof()

            async for line in read_input(reader, eof, output):
                try:
                    allowed, rejected = self.wire.receive(line)
                except ValueError:
                    continue
                if rejected is not None:
                    await write_output(output, json.dumps(rejected) + "\n")
                if allowed:
                    yield line

        write_output = runner._StdioOutput.write

        async def observed_output(output: Any, line: str) -> None:
            public = self.wire.send(line)
            if public is not None:
                await write_output(output, json.dumps(public) + "\n")

        with (
            patch.object(runner, "_make_call_tool_handler", wrap_handler),
            patch.object(runner, "_stdio_input", observed_input),
            patch.object(runner._StdioOutput, "write", observed_output),
            patch.object(
                GitAwareIndexManager, "_rebuild_repository_index_locked", observed_rebuild
            ),
            patch.object(EnhancedDispatcher, "_index_file_with_lexical_timeout", observed_file),
            patch.object(RepositoryRegistry, "publish_generation", observed_publish),
            patch.object(JSONRPCDispatcher, "_dispatch_notification", observed_notification),
        ):
            yield


def fresh_selection(registry_path: Path, name: str) -> tuple[str | None, set[Path]]:
    from mcp_server.storage.repository_registry import RepositoryRegistry

    matches = [repo for repo in RepositoryRegistry(registry_path).list_all() if repo.name == name]
    if len(matches) != 1 or not matches[0].index_generation or not matches[0].index_path:
        return None, set()
    with closing(
        sqlite3.connect(Path(matches[0].index_path).as_uri() + "?mode=ro", uri=True)
    ) as db:
        rows = db.execute("SELECT relative_path FROM files WHERE NOT is_deleted")
        return matches[0].index_generation, {Path(row[0]) for row in rows}


async def serve(args: argparse.Namespace, publish: Callable) -> None:
    from mcp_server.cli import stdio_runner

    origin = Path(stdio_runner.__file__).resolve()
    if not origin.is_relative_to(Path(sys.prefix).resolve()) or not sys.flags.isolated:
        raise ValueError("installed_runtime_required")
    mutation_claim = args.report.with_name("mutation-claimed")
    adapter = Adapter(
        args.arm,
        args.repository,
        require_status=args.require_status,
        status_only=args.status_only,
        mutation_claim=mutation_claim,
        arm_key=args.arm_key,
    )
    with adapter.install(stdio_runner):
        # This process exits once the report is out: a late SIGTERM must not lose it.
        await stdio_runner._serve(registry_path=args.registry, owns_process=True)
    # An empty report also closes the arm. A competing launcher cannot
    # publish an empty report over the launcher that owns the writer.
    if not adapter.requests and not claim_mutation(mutation_claim):
        return
    requests = []
    for request in adapter.requests:
        generation, files = fresh_selection(args.registry, args.repository)
        requests.append(
            {
                "ordinal": request.ordinal,
                "call_sha256": call_digest(args.arm_key, request.request_id),
                **token_projection(args.arm_key, request.request_id, request.token),
                "staged_files": len(request.files),
                "stage_sha256": (
                    hashlib.sha256(request.stage.encode()).hexdigest() if request.stage else None
                ),
                "stage_published": request.stage is not None and request.stage == request.published,
                "published_generation_sha256": (
                    hashlib.sha256(request.published.encode()).hexdigest()
                    if request.published else None
                ),
                "writer_started_ns": request.started_ns,
                "writer_settled_ns": request.settled_ns,
                "writer_success": request.writer_success,
                "cancelled": request.cancelled,
                "synthetic_updates": len(request.updates),
                "updates": request.updates,
                "fresh_generation_sha256": (
                    hashlib.sha256(generation.encode()).hexdigest() if generation else None
                ),
                "fresh_rows": len(files),
                "fresh_attributed_rows": len(files & request.files),
            }
        )
    publish(
        args.report,
        {
            "schema": "mcp_measurement_backend.v4",
            "client_projection": PROJECTION,
            "arm": args.arm,
            "arm_id": hashlib.sha256(bytes.fromhex(args.arm_key)).hexdigest(),
            "launcher_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "installed_module_sha256": hashlib.sha256(origin.read_bytes()).hexdigest(),
            "july_discovery": adapter.wire.july_discovery,
            "july_status": adapter.wire.status,
            "legacy": adapter.wire.legacy,
            "requests": requests,
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=["suppressed", "emitting"], required=True)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--require-status", action="store_true")
    parser.add_argument("--status-only", action="store_true")
    parser.add_argument("--arm-key", required=True, help=argparse.SUPPRESS)
    args = parser.parse_args()
    # The launcher runs under -I with the retained install's interpreter.
    receipts = runpy.run_path(str(Path(__file__).with_name("protocol_receipts.py")))
    if not receipts["is_digest"](args.arm_key):
        raise SystemExit("Invalid measurement arm key")
    receipts["private"](args.report.parent, directory=True)
    root = args.report.parent
    if args.registry != root / "registry.json" or args.report != root / "backend.json":
        raise SystemExit("Invalid measurement fixture paths")
    receipts["private"](args.registry)
    if args.report.exists() or args.report.is_symlink():
        raise SystemExit("Measurement report already exists")
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    asyncio.run(serve(args, receipts["publish"]))


if __name__ == "__main__":
    main()
