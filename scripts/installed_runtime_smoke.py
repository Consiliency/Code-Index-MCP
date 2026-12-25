#!/usr/bin/env python3
"""Disposable installed-runtime probe; copied outside the checkout by release_smoke."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

TOKEN = "release_smoke_token"
SOURCE = 'def release_smoke_token():\n    return "installed lexical fixture"\n'
COMPARATOR_SOURCE = 'def outside_scope_token():\n    return "untouched fixture"\n'
PASSWORD = "synthetic-smoke-admin-password-00000000"
#: TypeScript fixture for the network-denied first index (grammars must already
#: be in the image or cache; nothing may be downloaded).
TS_TOKEN = "releaseSmokeTypescriptToken"
TS_FILE = "shape.ts"
TS_SOURCE = (
    "export interface SmokeShape { area(): number }\n\n"
    f"export function {TS_TOKEN}(radius: number): number {{\n"
    "  return Math.PI * radius ** 2;\n"
    "}\n"
)


#: Grammar-location paths (not credentials) passed through so the probe uses the
#: caller's prefetched tree-sitter grammars instead of downloading them
#: (Consiliency/Code-Index-MCP#115).
GRAMMAR_ENV = ("TREE_SITTER_LANGUAGE_PACK_CACHE_DIR", "TREE_SITTER_LANGUAGE_PACK_LIBS_DIR")


def environment(root: Path) -> dict[str, str]:
    """Use only synthetic configuration, never operator credentials or live indexes."""
    grammar = {key: os.environ[key] for key in GRAMMAR_ENV if os.environ.get(key)}
    return {
        **grammar,
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "home" / ".config"),
        "MCP_REPO_REGISTRY": str(root / "registry.json"),
        "MCP_INDEX_STORAGE_PATH": str(root / "indexes"),
        "MCP_ALLOWED_ROOTS": str(root),
        "MCP_WORKSPACE_ROOT": str(root / "fixture"),
        "SEMANTIC_SEARCH_ENABLED": "false",
        "RERANKER_TYPE": "none",
        "MCP_AUTO_INDEX": "false",
        "MCP_METRICS_PORT": "0",
        "MCP_SKIP_PLUGIN_PREINDEX": "true",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "MCP_ENVIRONMENT": "development",
        "JWT_SECRET_KEY": "synthetic-smoke-jwt-key-00000000000000",
        "DEFAULT_ADMIN_PASSWORD": PASSWORD,
        "DEFAULT_ADMIN_EMAIL": "admin@localhost",
        "CORS_ORIGINS": "http://localhost",
    }


#: Directory name of a tree-sitter-language-pack cache root.
GRAMMAR_CACHE_DIR_NAME = "tree-sitter-language-pack"


def release_synthetic_root(root: Path, *, final: bool = False) -> None:
    """Let the host fixture owner remove synthetic smoke outputs under ``root``.

    Intermediate sweeps (later modes reuse ``root``) chmod every directory to
    0777 except a tree-sitter-language-pack cache, which must stay private:
    the pack refuses a group- or other-writable cache. The final sweep removes
    such a cache first, since nothing reuses ``root`` afterwards and its 0700
    directories would otherwise block host-side cleanup of a mounted root.
    Only caches inside ``root`` are touched, never the caller's cache.
    """
    root = Path(root)
    if final:
        resolved_root = root.resolve()
        for cache in sorted(root.rglob(GRAMMAR_CACHE_DIR_NAME)):
            if (
                cache.is_dir()
                and not cache.is_symlink()
                and cache.resolve().is_relative_to(resolved_root)
            ):
                shutil.rmtree(cache, ignore_errors=True)
    for path in root.rglob("*"):
        if GRAMMAR_CACHE_DIR_NAME in path.relative_to(root).parts:
            continue
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o777)


def command(argv: list[str], root: Path) -> None:
    subprocess.run(
        argv, cwd=root, env=environment(root), check=True, timeout=120, stdout=subprocess.DEVNULL
    )


def prepare(root: Path, entrypoint: str, *, comparator: bool = False) -> None:
    fixture = root / "fixture"
    fixture.mkdir()
    (root / "home").mkdir()
    (root / "unregistered").mkdir()
    (fixture / "smoke.py").write_text(SOURCE)
    if comparator:
        (fixture / "outside.py").write_text(COMPARATOR_SOURCE)
    (fixture / TS_FILE).write_text(TS_SOURCE)
    (fixture / ".gitignore").write_text(".mcp-index/\n")
    command(["git", "init", "-b", "main", str(fixture)], root)
    command(["git", "-C", str(fixture), "add", "."], root)
    command(
        [
            "git",
            "-C",
            str(fixture),
            "-c",
            "user.name=Smoke",
            "-c",
            "user.email=smoke@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "synthetic fixture",
        ],
        root,
    )
    command(
        [entrypoint, "repository", "register", str(fixture), "--no-auto-sync", "--no-artifacts"],
        root,
    )


def schema_probe(root: Path) -> None:
    import mcp_server
    from mcp_server.storage.sqlite_store import SQLiteStore

    module = Path(mcp_server.__file__).resolve()
    if "site-packages" not in module.parts:
        raise AssertionError(f"Probe imported checkout code: {module}")
    resources = files("mcp_server.storage").joinpath("migrations")
    assert resources.joinpath("007_schema_reconciliation.sql").is_file()
    for name in ("fresh", "upgrade"):
        path = root / f"{name}-schema.db"
        if name == "upgrade" and not path.exists():
            with sqlite3.connect(path) as conn:
                conn.executescript(resources.joinpath("001_initial_schema.sql").read_text())
                conn.execute("ALTER TABLE symbols ADD COLUMN token_count INTEGER")
                conn.execute("INSERT INTO repositories(path,name) VALUES('/retained','retained')")
        SQLiteStore(str(path)).close()
        SQLiteStore(str(path)).close()
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (7,)
            assert {"tracked_branch", "git_common_dir"} <= {
                row[1] for row in conn.execute("PRAGMA table_info(repositories)")
            }
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='update_chunk_timestamp'"
            ).fetchone()
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            if name == "upgrade":
                assert conn.execute("SELECT name FROM repositories").fetchall() == [("retained",)]
    print(
        json.dumps(
            {
                "schema": "passed",
                "version": version("index-it-mcp"),
                "module": str(module),
                "uid": getattr(os, "getuid", lambda: None)(),
            }
        )
    )


def payload(result, *, expected_error=False):
    assert result.is_error == expected_error, result
    return json.loads("".join(block.text for block in result.content if hasattr(block, "text")))


def rows(value):
    return value if isinstance(value, list) else value.get("results", [])


def check_ready_miss(value: object, storage_state: str) -> None:
    from protocol_receipts import require

    require(type(value) is dict, "ready_miss_payload")
    require(type(value.get("results")) is list and not value["results"], "ready_miss_results")
    readiness = value.get("readiness")
    require(type(readiness) is dict and readiness.get("state") == "ready", "ready_miss_reply")
    require(not value.get("code") and storage_state == "ready", "ready_miss_storage")


def check_unsupported_offer(error: object, offer: str, july: str) -> None:
    from protocol_receipts import keys, require

    keys(error, {"code", "message", "data"}, "unsupported_offer_error")
    require(error["code"] == -32022, "unsupported_offer_code")
    data = error["data"]
    keys(data, {"requested", "supported"}, "unsupported_offer_data")
    supported = data["supported"]
    require(
        type(supported) is list and all(type(item) is str for item in supported),
        "unsupported_offer_supported_type",
    )
    require(data["requested"] == offer and july in supported, "unsupported_offer_versions")


def unavailable(value, state, *, code="index_unavailable"):
    assert value["code"] == code, value
    assert value["safe_fallback"] == "native_search", value
    assert value["readiness"]["state"] == state, value


#: Tools every STDIO session must list.
REQUIRED_TOOLS = {"reindex", "search_code", "symbol_lookup", "get_status"}
#: A handshake-era protocol revision both mcp 1.x and 2.x serve; the server may negotiate another.
PROTOCOL_VERSION = "2025-06-18"


def initialize_probe(
    root: Path,
    entrypoint: str,
    *,
    timeout: float = 60.0,
    expected_version: str | None = None,
) -> None:
    """MCP initialize and tools/list over raw newline-delimited JSON-RPC.

    Uses no MCP client library, so it proves the installed server starts and
    answers whatever ``mcp`` version the install resolved (an import error in
    the server, such as mcp 2.x removing ``McpError``, fails here). The reply's
    ``serverInfo.version`` must be the installed ``index-it-mcp`` version, not
    the ``mcp`` library's (Consiliency/Code-Index-MCP#128).
    """
    if expected_version is None:
        expected_version = version("index-it-mcp")
    import queue
    import threading

    log_path = root / "initialize-stderr.log"
    with log_path.open("wb") as log:
        server = subprocess.Popen(
            [entrypoint, "stdio"],
            cwd=root,
            env=environment(root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
        )
        lines: queue.Queue[bytes | None] = queue.Queue()

        def read() -> None:
            for line in server.stdout:
                lines.put(line)
            lines.put(None)  # EOF: the server exited or closed stdout

        threading.Thread(target=read, daemon=True).start()

        def send(message: dict) -> None:
            server.stdin.write(json.dumps(message).encode() + b"\n")
            server.stdin.flush()

        def response(request_id: int) -> dict:
            while True:
                try:
                    line = lines.get(timeout=timeout)
                except queue.Empty:
                    raise RuntimeError(f"No JSON-RPC response {request_id} from STDIO") from None
                if line is None:
                    raise RuntimeError(
                        f"STDIO server exited before response {request_id} "
                        f"(exit code {server.wait(timeout=30)})"
                    )
                message = json.loads(line)
                if message.get("id") == request_id:
                    assert "error" not in message, message
                    return message["result"]

        try:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "release-smoke", "version": "0"},
                    },
                }
            )
            initialized = response(1)
            assert initialized["protocolVersion"], initialized
            assert initialized["serverInfo"]["name"], initialized
            assert initialized["serverInfo"].get("version") == expected_version, (
                f"serverInfo.version is {initialized['serverInfo'].get('version')!r}, "
                f"expected {expected_version!r}"
            )
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            names = {tool["name"] for tool in response(2)["tools"]}
            assert REQUIRED_TOOLS <= names, sorted(names)
        except BaseException:
            server.kill()
            server.wait(timeout=30)
            # Synthetic smoke root only: no operator configuration or credentials.
            sys.stderr.write(log_path.read_text(errors="replace")[-4000:])
            raise
        server.stdin.close()
        try:
            server.wait(timeout=30)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=30)
    print(
        json.dumps(
            {
                "stdio_initialize": "passed",
                "protocol_version": initialized["protocolVersion"],
                "server_version": initialized["serverInfo"]["version"],
                "tools": len(names),
            }
        )
    )


_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
_SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
_STDERR_SENTINEL = "WIRE_PRIVATE_DIAGNOSTIC_SENTINEL"


def _json_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _installed_identity(witness: dict, install: Path, executable: Path, pid: int) -> dict:
    from protocol_receipts import CAPS, require, wheel_version

    require(witness["pid"] == pid, "identity_pid")
    require(witness["prefix"] == str(install / "venv"), "identity_prefix")
    require(witness["executable"] == str(executable.resolve()), "identity_executable")
    require(witness["python"][:2] >= [3, 14], "identity_python")
    for key, relative in (("project", "mcp_server"), ("sdk", "mcp"), ("types", "mcp_types")):
        module = Path(witness["modules"][key])
        require(
            module.is_relative_to(install / "venv")
            and module.parent.name == relative
            and module.parent.parent.name == "site-packages",
            "identity_origin",
        )
    require(
        witness["versions"]
        == {
            "index-it-mcp": wheel_version(next((install / "wheel").glob("*.whl"))),
            "mcp": "2.3.0",
            "mcp-types": "2.3.0",
        },
        "identity_sdk",
    )
    require(all(witness[k] == expected for k, expected in CAPS.items()), "identity_caps")
    return {
        "origin": "retained_venv",
        **{
            key: witness[key]
            for key in ("pid", "python", "versions", "workers", "memory_bytes", "rss_bytes")
        },
    }


class _ProtocolConnection:
    def __init__(self, child, *, modern: bool):
        self.child = child
        self.modern = modern
        self.frames = []

    async def request(
        self,
        method: str,
        params: dict,
        *,
        offer: str = "2026-07-28",
        expect_error: bool = False,
        capabilities: dict | None = None,
        observation: dict | None = None,
    ) -> tuple[dict, dict]:
        index = len(self.frames) + 1
        if self.modern:
            params = {
                **params,
                "_meta": {
                    _VERSION_KEY: offer,
                    "io.modelcontextprotocol/clientInfo": {"name": "wire-probe", "version": "0"},
                    "io.modelcontextprotocol/clientCapabilities": capabilities if capabilities is not None else {},
                },
            }
        message = {"jsonrpc": "2.0", "id": index, "method": method, "params": params}
        serialized = json.dumps(message).encode()
        if observation is not None:
            outgoing = json.loads(serialized)["params"]
            metadata = outgoing["_meta"]
            observation["request"] = {
                "offer": metadata[_VERSION_KEY],
                "client": metadata["io.modelcontextprotocol/clientInfo"],
                "capabilities": metadata["io.modelcontextprotocol/clientCapabilities"],
                "task_present": "task" in outgoing,
                "task": outgoing.get("task"),
            }
        started = time.monotonic_ns()
        self.child.stdin.write(serialized + b"\n")
        await self.child.stdin.drain()
        line = await asyncio.wait_for(self.child.stdout.readline(), timeout=25)
        reply = json.loads(line)
        assert type(reply["id"]) is int and reply["id"] == index and reply["jsonrpc"] == "2.0"
        member = "error" if expect_error else "result"
        assert set(reply) == {"jsonrpc", "id", member}
        frame = {
            "method": method,
            "operation": params["name"] if method == "tools/call" else method,
            "mode": "sync",
            "variant": (
                "obsolete_task" if "task" in params
                else "unsupported_declaration" if capabilities
                else "ordinary"
            ),
            "sent": index,
            "pid": self.child.pid,
            "received": reply["id"],
            "elapsed_ns": time.monotonic_ns() - started,
            "commit_count": 0,
        }
        self.frames.append(frame)
        return reply[member], frame

    async def initialized(self) -> None:
        message = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.child.stdin.write(json.dumps(message).encode() + b"\n")
        await self.child.stdin.drain()
        self.frames.append(
            {
                "method": message["method"],
                "operation": message["method"],
                "mode": "sync",
                "variant": "ordinary",
                "sent": len(self.frames) + 1,
                "pid": self.child.pid,
                "received": None,
                "elapsed_ns": 0,
                "envelope": "notification",
                "shape": {},
                "outcome": "sent",
                "sha256": _json_digest({}),
                "commit_count": 0,
            }
        )

    async def catalog(self, method: str) -> dict:
        from protocol_receipts import CATALOG, JULY

        params = (
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "wire-probe", "version": "0"},
            }
            if method == "initialize"
            else {}
        )
        raw, frame = await self.request(method, params)
        identity = {"name": "code-index-mcp-fast-search", "version": version("index-it-mcp")}
        shape = {"identity_matches": True}
        expected_keys = set()
        if self.modern:
            assert raw["_meta"] == {_SERVER_INFO_KEY: identity}
            assert raw["resultType"] == "complete"
            assert type(raw["ttlMs"]) is int and raw["ttlMs"] == 0
            assert raw["cacheScope"] == "private"
            expected_keys.update({"resultType", "ttlMs", "cacheScope", "_meta"})
            shape.update({"resultType": "complete", "ttlMs": 0, "cacheScope": "private"})
        if method == "server/discover":
            assert raw["supportedVersions"] == [JULY]
            assert raw["capabilities"] == {"tools": {"listChanged": False}}
            assert type(raw["instructions"]) is str and raw["instructions"]
            expected_keys.update({"supportedVersions", "capabilities", "instructions"})
            shape.update({"versions": [JULY], "capabilities": raw["capabilities"]})
        elif method == "tools/list":
            assert tuple(tool["name"] for tool in raw["tools"]) == CATALOG
            for tool in raw["tools"]:
                keys = {
                    "name",
                    "title",
                    "description",
                    "inputSchema",
                    "outputSchema",
                    "annotations",
                }
                if not self.modern and tool["name"] in {"reindex", "write_summaries"}:
                    keys.add("execution")
                    assert tool["execution"] == {"taskSupport": "optional"}
                assert set(tool) == keys
            expected_keys.add("tools")
            shape["tools"] = list(CATALOG)
        else:
            assert raw["serverInfo"] == identity and raw["protocolVersion"] == "2025-11-25"
            expected_keys.update({"serverInfo", "protocolVersion", "capabilities", "instructions"})
            shape["negotiated"] = "2025-11-25"
        assert raw.keys() == expected_keys
        frame.update(
            envelope="rpc_result", outcome="success", shape=shape, sha256=_json_digest(shape)
        )
        return raw

    async def call(
        self, name: str, arguments: dict, outcome: str, *, obsolete: bool = False,
        capabilities: dict | None = None, observation: dict | None = None,
    ) -> dict:
        params = {"name": name, "arguments": arguments}
        if obsolete:
            params["task"] = {"ttl": 60_000}
        raw, frame = await self.request(
            "tools/call", params, capabilities=capabilities, observation=observation,
        )
        keys = {"isError", "content", "structuredContent"}
        if self.modern:
            keys.update({"resultType", "_meta"})
            assert raw["resultType"] == "complete"
            assert raw["_meta"] == {
                _SERVER_INFO_KEY: {
                    "name": "code-index-mcp-fast-search",
                    "version": version("index-it-mcp"),
                }
            }
        assert raw.keys() == keys
        error = outcome in {"handshake_required", "index_unavailable"}
        assert raw["isError"] is error
        (content,) = raw["content"]
        assert content.keys() == {"type", "text"} and content["type"] == "text"
        data = raw["structuredContent"]
        decoded = json.loads(content["text"])
        assert decoded == (data["results"] if isinstance(decoded, list) else data)
        if error:
            assert data["code"] == outcome
        elif name == "reindex":
            assert data["mutation_performed"] is True
        shape = {"isError": error, "text": "json", "structured": True}
        frame.update(
            envelope="tool_result", outcome=outcome, shape=shape, sha256=_json_digest(shape)
        )
        if observation is not None:
            observation["response"] = {
                "resultType": raw["resultType"], "server": raw["_meta"][_SERVER_INFO_KEY],
                "text_matches": True, "task_free": True,
            }
        return data


async def protocol_probe(root: Path, entrypoint: str) -> None:
    from protocol_receipts import (
        CAPS,
        CLAIMS_DECLARATIONS,
        JULY,
        PACKAGED,
        ReceiptError,
        binding,
        load,
        outcome_id,
        publish,
        storage_id,
        wire_case,
    )
    from mcp_server.cli import stdio_runner
    from mcp_server.core.repo_resolver import RepoResolver
    from mcp_server.storage.repository_registry import RepositoryRegistry
    from mcp_server.storage.store_registry import StoreRegistry

    from secrets import token_hex

    import psutil

    stage = "startup"
    started = time.time_ns()
    sessions = {}
    storage = []
    generations = {}
    install = Path(entrypoint).parent.parent.parent
    receipt = Path(os.environ["MCP_WIRE_RECEIPT"])
    manifest = load(Path(os.environ["MCP_WIRE_MANIFEST"]))
    phase = os.environ.get("MCP_WIRE_PHASE", "WIRE")
    assert manifest["phase"] == phase
    declarations = []
    python = install / "venv/bin/python"
    secret = token_hex(32)
    fixture = root / "fixture"
    source = fixture / "smoke.py"
    sibling = root / "sibling"
    search = {"repository": str(fixture), "query": TOKEN, "semantic": False}
    env = environment(root)
    env.update(
        {
            "MCP_PROTOCOL_STARTUP_WITNESS": "1",
            "PYTHON_DOTENV_DISABLED": "1",
            "MCP_MAX_PLUGIN_WORKERS": "2",
            "MCP_MAX_MEMORY_MB": "512",
            **{
                name: "2"
                for name in (
                    "OMP_NUM_THREADS",
                    "OPENBLAS_NUM_THREADS",
                    "MKL_NUM_THREADS",
                    "RAYON_NUM_THREADS",
                )
            },
        }
    )

    def classify(path: Path):
        registry = RepositoryRegistry(registry_path=root / "registry.json")
        return RepoResolver(registry, StoreRegistry.for_registry(registry)).classify(path)

    def readiness(path: Path) -> str:
        return classify(path).state.value

    def indexed_symbol(database: Path, name: str) -> tuple:
        with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT files.relative_path, symbols.line_start, files.content_hash "
                "FROM symbols JOIN files ON symbols.file_id = files.id "
                "WHERE symbols.name = ? AND COALESCE(files.is_deleted, 0) = 0",
                (name,),
            ).fetchall()
        (symbol,) = rows
        return symbol

    def observe(
        wire: _ProtocolConnection, session: str, frames: list[int], timing: str, scope: str
    ) -> dict:
        state = classify(fixture)
        generation = None
        symbols = {}
        if state.ready:
            database = Path(state.index_path)
            generation = generations.setdefault(database, len(generations) + 1)
            for label, name, filename, contents in (
                ("target", TOKEN, "smoke.py", SOURCE),
                ("comparator", "outside_scope_token", "outside.py", COMPARATOR_SOURCE),
            ):
                actual = indexed_symbol(database, name)
                assert actual == (filename, 1, hashlib.sha256(contents.encode()).hexdigest())
                symbols[label] = _json_digest(actual)
        witness = {
            "kind": "independent_storage",
            "session": session,
            "frames": frames,
            "timing": timing,
            "scope": scope,
            "state": state.state.value,
            "generation": generation,
            "symbols": symbols,
            "witness_id": storage_id(session, frames[0], timing),
            "read_after": len(wire.frames),
        }
        storage.append(witness)
        return witness

    def check_hit(value: dict, token: str = TOKEN) -> None:
        matches = rows(value)
        assert any(
            (fixture / row["file"]).resolve() == source and token in row["snippet"]
            for row in matches
        )

    @contextlib.asynccontextmanager
    async def connected(label, *, auth=False, modern=True, omit_cap=False, verifier=False):
        child_env = dict(env)
        if auth:
            child_env["MCP_CLIENT_SECRET"] = secret
        if omit_cap:
            child_env.pop("MCP_MAX_PLUGIN_WORKERS")
        if label == "first_call":
            # Python emits an invalid warning-action diagnostic before importing the backend.
            child_env["PYTHONWARNINGS"] = _STDERR_SENTINEL
        argv = [entrypoint, "stdio"]
        if verifier:
            argv = [manifest["verifier_python"], "-m", "mcp_server.cli.stdio_runner"]
        child = await asyncio.create_subprocess_exec(
            *argv,
            cwd=root,
            env=child_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=4 * 1024 * 1024,
        )
        loop = asyncio.get_running_loop()
        startup = loop.create_future()
        diagnostics = 0
        evictions = 0
        sentinel_seen = False
        backend_peak = 0
        workers_peak = 0

        async def sample_rss():
            nonlocal backend_peak, workers_peak
            process = psutil.Process(child.pid)
            while child.returncode is None:
                try:
                    backend_peak = max(backend_peak, process.memory_info().rss)
                    worker_rss = 0
                    for worker in process.children(recursive=True):
                        with contextlib.suppress(psutil.NoSuchProcess):
                            worker_rss += worker.memory_info().rss
                    workers_peak = max(workers_peak, worker_rss)
                except psutil.NoSuchProcess:
                    return
                await asyncio.sleep(0.05)

        async def drain_stderr():
            nonlocal diagnostics, evictions, sentinel_seen
            async for line in child.stderr:
                if line.startswith(b"MCP_PROTOCOL_STARTUP ") and not startup.done():
                    startup.set_result(json.loads(line.partition(b" ")[2]))
                else:
                    diagnostics += 1
                    evictions += int(b" plugin, freed " in line and b"Evicted " in line)
                    sentinel_seen |= _STDERR_SENTINEL.encode() in line
            if not startup.done():
                startup.set_exception(ReceiptError("startup_missing"))

        drain = asyncio.create_task(drain_stderr())
        sampler = asyncio.create_task(sample_rss())
        connection = _ProtocolConnection(child, modern=modern)
        try:
            witness = await asyncio.wait_for(startup, 20)
            identity = _installed_identity(witness, install, python, child.pid)
            yield connection
            child.stdin.close()
            trailing = await asyncio.wait_for(child.stdout.read(), 10)
            assert not trailing
            assert await asyncio.wait_for(child.wait(), 10) == 0
            await drain
            assert diagnostics > 0
            assert sentinel_seen is (label == "first_call")
            for frame in connection.frames:
                frame["outcome_id"] = outcome_id(
                    phase, frame["operation"], frame["mode"], frame["outcome"]
                )
            sessions[label] = {
                "identity": identity,
                "frames": connection.frames,
                "stderr_lines": diagnostics,
                "reported_evictions": evictions,
                "stderr_control_seen": sentinel_seen,
                "backend_peak_rss": max(backend_peak, identity["rss_bytes"]),
                "worker_tree_peak_rss": workers_peak,
                "exit_code": child.returncode,
            }
            for witness in storage:
                if witness["session"] == label:
                    witness["pid"] = child.pid
        finally:
            if child.returncode is None:
                child.terminate()
                try:
                    await asyncio.wait_for(child.wait(), 5)
                except TimeoutError:
                    if child.returncode is None:
                        child.kill()
                    await child.wait()
            if not drain.done():
                drain.cancel()
            sampler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sampler
            with contextlib.suppress(asyncio.CancelledError):
                await drain

    try:
        probe = _installed_identity(stdio_runner._startup_witness(), install, python, os.getpid())
        startup_witness = stdio_runner._startup_witness()
        for invalid, reason in (
            ({**startup_witness, "workers": 3}, "identity_caps"),
            (
                {
                    **startup_witness,
                    "modules": {
                        **startup_witness["modules"],
                        "project": str(root / "mcp_server/__init__.py"),
                    },
                },
                "identity_origin",
            ),
        ):
            try:
                _installed_identity(invalid, install, python, os.getpid())
            except ReceiptError as failure:
                assert str(failure) == reason
            else:
                raise AssertionError(reason)
        assert manifest["fixture_sha256"] == _json_digest([SOURCE, COMPARATOR_SOURCE])
        assert manifest["config_sha256"] == _json_digest(CAPS)
        stage = "setup"
        prepare(root, entrypoint, comparator=True)
        command(["git", "-C", str(fixture), "worktree", "add", "-b", "linked", str(sibling)], root)

        def common(path: Path) -> str:
            return subprocess.check_output(
                ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                env=env,
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()

        assert common(sibling) == common(fixture)
        stage = "identity"
        for flag, reason in (("omit_cap", "identity_caps"), ("verifier", "identity_prefix")):
            try:
                async with connected("negative", **{flag: True}):
                    raise AssertionError("identity control unexpectedly accepted")
            except ReceiptError as error:
                assert str(error) == reason

        stage = "transitions"
        async with connected(stage, auth=True) as wire:
            assert (
                observe(wire, stage, [1, 2, 3], "before", "repository")["state"] == "missing_index"
            )
            discover = await wire.catalog("server/discover")
            listed = await wire.catalog("tools/list")
            await wire.call("search_code", search, "handshake_required")
            await wire.call("handshake", {"secret": token_hex(32)}, "handshake_required")
            await wire.call("search_code", search, "handshake_required")
            assert (await wire.call("handshake", {"secret": secret}, "success")) == {
                "authenticated": True
            }
            unavailable(
                await wire.call("search_code", search, "index_unavailable"), "missing_index"
            )
            assert (
                observe(wire, stage, [6, 7, 8, 9], "before", "repository")["state"]
                == "missing_index"
            )
            assert await wire.catalog("server/discover") == discover
            assert await wire.catalog("tools/list") == listed
            rebuilt = await wire.call("reindex", {"repository": str(fixture)}, "success")
            assert "error" not in rebuilt
            wire.frames[-1]["commit_count"] = None
            assert observe(wire, stage, [10, 11, 12, 13], "after", "repository")["state"] == "ready"
            assert await wire.catalog("server/discover") == discover
            assert await wire.catalog("tools/list") == listed
            check_hit(await wire.call("search_code", search, "hit"))
        async with connected("fresh_auth", auth=True) as wire:
            await wire.call("search_code", search, "handshake_required")

        stage = "queries"
        async with connected(stage) as wire:
            symbol = await wire.call(
                "symbol_lookup", {"repository": str(fixture), "symbol": TOKEN}, "hit"
            )
            assert symbol["symbol"] == TOKEN and symbol["line"] == 1
            assert (fixture / symbol["defined_in"]).resolve() == source
            check_hit(await wire.call("search_code", search, "hit"))
            miss = await wire.call(
                "search_code", {**search, "query": "missing_811993"}, "ready_miss"
            )
            storage_state = observe(wire, stage, [3], "after", "repository")["state"]
            check_ready_miss(miss, storage_state)
            frame = wire.frames[-1]
            frame["shape"].update(
                readiness=miss["readiness"]["state"], results_count=len(miss["results"])
            )
            frame["sha256"] = _json_digest(frame["shape"])
            for invalid, reason in (
                (
                    {key: value for key, value in miss.items() if key != "results"},
                    "ready_miss_results",
                ),
                ({**miss, "readiness": {"state": "missing_index"}}, "ready_miss_reply"),
            ):
                try:
                    check_ready_miss(invalid, storage_state)
                except ReceiptError as error:
                    assert str(error) == reason
                else:
                    raise AssertionError(reason)
            refused = await wire.call(
                "search_code", {**search, "repository": str(sibling)}, "index_unavailable"
            )
            unavailable(refused, "unsupported_worktree")
            assert readiness(sibling) == "unsupported_worktree" and readiness(fixture) == "ready"

        stage = "retry"
        async with connected(stage) as wire:
            offer = "2099-01-01"
            error, frame = await wire.request("server/discover", {}, offer=offer, expect_error=True)
            check_unsupported_offer(error, offer, JULY)
            for supported in (JULY, {JULY: True}, [JULY, 7]):
                invalid = {**error, "data": {**error["data"], "supported": supported}}
                try:
                    check_unsupported_offer(invalid, offer, JULY)
                except ReceiptError as failure:
                    assert str(failure) == "unsupported_offer_supported_type"
                else:
                    raise AssertionError("unsupported_offer_supported_type")
            shape = {"code": -32022, "request_matches": True, "supports_july": True}
            frame.update(
                envelope="rpc_error",
                outcome="unsupported_version",
                shape=shape,
                sha256=_json_digest(shape),
            )
            await wire.catalog("server/discover")
        stage = "first_call"
        async with connected(stage) as wire:
            check_hit(await wire.call("search_code", search, "hit"))
        stage = "november"
        async with connected(stage, modern=False) as wire:
            await wire.catalog("initialize")
            await wire.initialized()
            await wire.catalog("tools/list")
            check_hit(await wire.call("search_code", search, "hit"))
        stage = "mutations"
        async with connected(stage) as wire:
            mutations = []
            for obsolete in (False, True):
                frame = len(wire.frames) + 1
                before = observe(wire, stage, [frame], "before", "target")
                changed = await wire.call(
                    "reindex", {"path": str(source)}, "success", obsolete=obsolete
                )
                assert changed.keys() == {
                    "path",
                    "mode",
                    "indexed_files",
                    "durable_files",
                    "mutation_performed",
                    "message",
                }
                assert Path(changed["path"]) == source and changed["mode"] == "file"
                assert changed["mutation_performed"] is True
                assert changed["indexed_files"] == changed["durable_files"] == 1
                after = observe(wire, stage, [frame], "after", "target")
                assert after["generation"] != before["generation"]
                assert after["symbols"] == before["symbols"]
                wire.frames[-1]["commit_count"] = None
                mutations.append(changed)
                check_hit(await wire.call("search_code", search, "hit"))
            assert mutations[0] == mutations[1]

        if phase == "CLAIMS":
            stage = "july_declarations"
            async with connected(stage) as wire:
                results = []
                for case_id, (capabilities, task) in CLAIMS_DECLARATIONS.items():
                    observation = {
                        "case_id": case_id, "evidence_kind": "packaged_stdio", "session": stage,
                    }
                    result = await wire.call(
                        "search_code", search, "hit", obsolete=task is not None,
                        capabilities=capabilities, observation=observation,
                    )
                    check_hit(result)
                    results.append(rows(result))
                    observation["response"]["fixture_hit"] = True
                    declarations.append(observation)
                assert all(result == results[0] for result in results)
            for observation, frame in zip(declarations, sessions[stage]["frames"], strict=True):
                observation["frame_sha256"] = _json_digest(frame)
                observation["observation_id"] = _json_digest([binding(manifest), observation])

        stage = "streams"
        publish(
            receipt,
            {
                "schema": (
                    "mcp_protocol_claims_wire.v1" if phase == "CLAIMS" else "mcp_protocol_wire.v1"
                ),
                **({"declarations": declarations} if phase == "CLAIMS" else {}),
                "binding": {
                    **binding(manifest),
                    **({"candidate_tree": manifest["candidate_tree"]} if phase == "CLAIMS" else {}),
                },
                "started_ns": started,
                "elapsed_ns": time.time_ns() - started,
                "probe": probe,
                "sessions": sessions,
                "storage": storage,
                "witnesses": {
                    "sibling_common_dir": True,
                    "default_ready_after_sibling": True,
                    "wrong_interpreter": "identity_prefix",
                    "missing_cap": "identity_caps",
                },
                "cases": [wire_case(case, storage) for case in PACKAGED],
            },
        )
    except Exception:
        print(f"WIRE probe failed ({stage})", file=sys.stderr)
        raise SystemExit(1) from None


async def stdio_probe(root: Path, entrypoint: str) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    fixture = str(root / "fixture")
    params = StdioServerParameters(
        command=entrypoint, args=["stdio"], env=environment(root), cwd=str(root)
    )
    for attempt in range(2):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=60.0) as client:
                await client.initialize()
                tools = await client.list_tools()
                assert REQUIRED_TOOLS <= {tool.name for tool in tools.tools}
                if attempt == 0:
                    rebuilt = payload(await client.call_tool("reindex", {"repository": fixture}))
                    assert "error" not in rebuilt, rebuilt
                found = payload(
                    await client.call_tool(
                        "search_code", {"query": TOKEN, "repository": fixture, "semantic": False}
                    )
                )
                assert rows(found), found
                symbol = payload(
                    await client.call_tool(
                        "symbol_lookup", {"symbol": TOKEN, "repository": fixture}
                    )
                )
                assert symbol.get("symbol", symbol.get("name")) == TOKEN, symbol
                miss = payload(
                    await client.call_tool(
                        "search_code",
                        {"query": "nonexistent_literal_739195", "repository": fixture},
                    )
                )
                assert rows(miss) == [] and not (isinstance(miss, dict) and miss.get("code")), miss
                refused = payload(
                    await client.call_tool(
                        "search_code", {"query": TOKEN, "repository": str(root / "unregistered")}
                    ),
                    expected_error=True,
                )
                unavailable(refused, "unregistered_repository")
                status = payload(await client.call_tool("get_status", {}))
                assert any(
                    row.get("readiness") == "ready" for row in status["repositories"]
                ), status
                command(["git", "-C", fixture, "checkout", "-b", f"unsupported-{attempt}"], root)
                try:
                    refused = payload(
                        await client.call_tool(
                            "search_code", {"query": TOKEN, "repository": fixture}
                        ),
                        expected_error=True,
                    )
                    unavailable(refused, "wrong_branch")
                finally:
                    command(["git", "-C", fixture, "checkout", "main"], root)
        print(json.dumps({"stdio_session": attempt + 1, "queries": "passed"}))


async def typescript_probe(root: Path, entrypoint: str, offline: bool) -> None:
    """First index of a TypeScript file, then search and symbol lookup, over STDIO.

    With ``offline`` the probe first proves the process has no network (only
    the loopback interface) and is not root, so a pass means the grammars came
    from the prewarmed image or cache.
    """
    import socket

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    interfaces = sorted(name for _, name in socket.if_nameindex())
    if offline:
        assert interfaces == ["lo"], f"network is not disabled: {interfaces}"
        assert os.getuid() != 0, "the offline TypeScript probe must not run as root"
    fixture = str(root / "fixture")
    params = StdioServerParameters(
        command=entrypoint, args=["stdio"], env=environment(root), cwd=str(root)
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=120.0) as client:
            await client.initialize()
            rebuilt = payload(await client.call_tool("reindex", {"repository": fixture}))
            assert "error" not in rebuilt and rebuilt.get("mutation_performed"), rebuilt
            assert rebuilt["recovery"]["coverage"]["state"] == "complete", rebuilt
            found = rows(
                payload(
                    await client.call_tool(
                        "search_code",
                        {"query": TS_TOKEN, "repository": fixture, "semantic": False},
                    )
                )
            )
            assert found and all(str(row["file"]).endswith(TS_FILE) for row in found), found
            symbol = payload(
                await client.call_tool("symbol_lookup", {"symbol": TS_TOKEN, "repository": fixture})
            )
            assert symbol.get("symbol", symbol.get("name")) == TS_TOKEN, symbol
            assert str(symbol["defined_in"]).endswith(TS_FILE), symbol
            assert symbol["kind"] == "function" and symbol["line"] == 3, symbol
    print(
        json.dumps(
            {
                "typescript_first_index": "passed",
                "offline": offline,
                "uid": os.getuid(),
                "interfaces": interfaces,
                "symbol": {key: symbol[key] for key in ("kind", "line")},
            }
        )
    )


def python_probe(root: Path) -> None:
    from mcp_server import ClientSearchOptions, open_client
    from mcp_server.cli.bootstrap import initialize_stateless_services

    stores, resolver, dispatcher, registry, manager = initialize_stateless_services(
        root / "registry.json"
    )
    try:
        repo = registry.list_all()[0]
        result = manager.rebuild_repository_index(repo.repository_id)
        assert result.action == "full_index", result.error
    finally:
        dispatcher.shutdown()
        stores.shutdown()
    with open_client(
        workspace_root=root / "fixture", registry_path=root / "registry.json"
    ) as client:
        assert client.search_code(ClientSearchOptions(query=TOKEN)).results
        assert not client.search_code(ClientSearchOptions(query="absent_data_84963")).results
        assert client.symbol_lookup(TOKEN).found
    print(json.dumps({"python_client": "passed"}))


def http_probe(root: Path, url: str, rebuild: bool) -> None:
    def request(path, *, query=None, data=None, token=None, forwarded=None):
        if query:
            path += "?" + urlencode(query)
        headers = {"Content-Type": "application/json"}
        if forwarded:
            headers["X-Forwarded-For"] = forwarded
        if token:
            headers["Authorization"] = "Bearer " + token
        req = Request(
            url + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers=headers,
        )
        try:
            with urlopen(req, timeout=120) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            try:
                return exc.code, json.load(exc)
            except json.JSONDecodeError:
                raise AssertionError(f"HTTP {exc.code} returned non-JSON for {path}") from exc

    assert os.getuid() != 0, "Container probe must run as the configured non-root user"
    prior_session = root / "synthetic-http-session.json"
    if not rebuild:
        prior = json.loads(prior_session.read_text())
        code, _ = request("/status", token=prior["access_token"])
        assert code == 401, "access session survived process restart"
        code, _ = request(
            "/api/v1/auth/refresh", query={"refresh_token": prior["refresh_token"]}, data={}
        )
        assert code == 401, "refresh session survived process restart"
    code, auth = request("/api/v1/auth/login", data={"username": "admin", "password": PASSWORD})
    assert code == 200, code
    if rebuild:
        prior_session.write_text(
            json.dumps({key: auth[key] for key in ("access_token", "refresh_token")})
        )
        prior_session.chmod(0o600)
    token = auth["access_token"]
    fixture = str(root / "fixture")
    if rebuild:
        code, value = request("/reindex", query={"repository": fixture}, data={}, token=token)
        assert code == 200 and value.get("status") in {"completed", "success"}, (code, value)
    code, value = request(
        "/search", query={"q": TOKEN, "repository": fixture}, token=token, forwarded="198.51.100.77"
    )
    assert code == 200 and rows(value), (code, value)
    code, value = request(
        "/search", query={"q": "nonexistent_literal_739195", "repository": fixture}, token=token
    )
    assert code == 200 and rows(value) == [], (code, value)
    code, value = request("/symbol", query={"symbol": TOKEN, "repository": fixture}, token=token)
    assert code == 200 and value.get("symbol", value.get("name")) == TOKEN, (code, value)
    code, value = request(
        "/search", query={"q": TOKEN, "repository": str(root / "unregistered")}, token=token
    )
    assert code == 503, (code, value)
    unavailable(value["detail"], "unregistered_repository", code="unregistered_repository")
    branch = "unsupported-http-" + ("first" if rebuild else "restart")
    command(["git", "-C", fixture, "checkout", "-b", branch], root)
    try:
        code, value = request("/search", query={"q": TOKEN, "repository": fixture}, token=token)
        assert code == 503, (code, value)
        unavailable(value["detail"], "wrong_branch", code="wrong_branch")
    finally:
        command(["git", "-C", fixture, "checkout", "main"], root)
    print(json.dumps({"http_queries": "passed", "after_restart": not rebuild}))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--mode",
        choices=[
            "prepare",
            "schema",
            "python",
            "initialize",
            "stdio",
            "typescript",
            "http",
            "protocol",
        ],
        required=True,
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="typescript mode: require a non-root process with no network interface",
    )
    parser.add_argument("--entrypoint", default="index-it-mcp")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--restart", action="store_true")
    args = parser.parse_args()
    if args.mode == "protocol":
        os.environ.update(environment(args.root))
        asyncio.run(protocol_probe(args.root, args.entrypoint))
        return
    os.environ.update(environment(args.root))
    try:
        if args.mode == "prepare":
            prepare(args.root, args.entrypoint)
        elif args.mode == "schema":
            schema_probe(args.root)
        elif args.mode == "python":
            python_probe(args.root)
        elif args.mode == "initialize":
            initialize_probe(args.root, args.entrypoint)
        elif args.mode == "stdio":
            asyncio.run(stdio_probe(args.root, args.entrypoint))
        elif args.mode == "typescript":
            asyncio.run(typescript_probe(args.root, args.entrypoint, args.offline))
        else:
            http_probe(args.root, args.url, not args.restart)
    finally:
        # Only synthetic smoke outputs; later modes reuse the root.
        release_synthetic_root(args.root)


if __name__ == "__main__":
    main()
