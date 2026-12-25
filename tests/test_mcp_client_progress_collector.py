"""Controls for the local version probe and open record boundary."""

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from mcp_server.cli import stdio_runner
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from scripts import collect_mcp_client_progress as collector
from scripts.collect_mcp_client_progress import parse_version
from scripts.installed_runtime_smoke import _ProtocolConnection, environment
from scripts.mcp_client_measurement_server import Adapter, Wire
from tests.test_git_index_manager import _make_git_repo
from tests.test_mcp2_stdio_wire import MODERN_META
from tests.test_mcp_sync_cancellation import _commit, _recorded_stdio, _serve, repository


@pytest.mark.parametrize(
    "output",
    [
        "fixture version 2.1.331",
        "2.1.331 (Other Client)\n",
        "2.1.331 (Claude Code)\nMEASURE_RAW_SENTINEL",
        "",
    ],
    ids=("wrong_shape", "wrong_client", "extra_text", "empty"),
)
def test_version_probe_excludes_unexpected_output(output: str) -> None:
    assert parse_version(output) is None


def test_version_probe_accepts_named_client() -> None:
    assert parse_version("2.1.331 (Claude Code)\n") == "2.1.331"


class Output:
    def __init__(self) -> None:
        self.frames = []
        self.blocked = False
        self.transport = self

    def is_closing(self) -> bool:
        return False

    def get_write_buffer_size(self) -> int:
        return int(self.blocked)

    def get_write_buffer_limits(self) -> tuple[int, int]:
        return 0, 1

    def write(self, raw: bytes) -> None:
        self.frames.append(json.loads(raw))


def test_lifetime_and_backpressure() -> None:
    async def exercise() -> None:
        adapter = Adapter("emitting", "fixture", mutation_limit=8)
        output = Output()
        adapter.output = SimpleNamespace(writer=output)
        session = object()
        old = adapter.begin(session, 10, 0)
        other = adapter.begin(session, "10", "other")
        adapter.emit(old, 1)
        adapter.emit(old, 2)
        adapter.cancel(True)
        adapter.cancel(10)
        old.next_send = 0
        adapter.emit(old, 99)
        new = adapter.begin(session, 10, "new")
        adapter.loop.call_soon(adapter.emit, old, 99)
        output.blocked = True
        adapter.emit(new, 1)
        output.blocked = False
        adapter.emit(new, 1)
        adapter.emit(other, 2)
        await asyncio.sleep(0)
        adapter.close(new)
        new.next_send = 0
        adapter.emit(new, 99)
        reused = adapter.begin(session, 10, 0)
        adapter.emit(reused, 1)
        adapter.close(reused)
        reused.next_send = 0
        adapter.emit(reused, 99)
        for request_id, token in [(31, True), (32, None)]:
            adapter.emit(adapter.begin(session, request_id, token), 1)
        adapter.disconnect()
        other.next_send = 0
        adapter.emit(other, 99)
        assert [frame["params"] for frame in output.frames] == [
            {"progressToken": 0, "progress": 1},
            {"progressToken": "new", "progress": 1},
            {"progressToken": "other", "progress": 2},
            {"progressToken": 0, "progress": 1},
        ]
        assert old.cancelled and not other.cancelled

    asyncio.run(exercise())


@pytest.mark.asyncio
async def test_handler_closes_lifetime_on_success_and_error(monkeypatch) -> None:
    adapter = Adapter("emitting", "fixture", mutation_limit=2)
    output = Output()
    adapter.output = SimpleNamespace(writer=output)
    session = object()
    handled = []

    async def handle(ctx, _params):
        active = adapter.current.get()
        handled.append(active)
        adapter.emit(active, 1)
        if ctx.request_id == 2:
            raise RuntimeError("fixture failure")
        return "completed"

    monkeypatch.setattr(stdio_runner, "_make_call_tool_handler", lambda _: handle)
    params = SimpleNamespace(name="reindex", arguments={"repository": "fixture"}, task=None)
    with adapter.install(stdio_runner):
        tool = stdio_runner._make_call_tool_handler(None)
        for request_id in (1, 2):
            context = SimpleNamespace(
                session=session,
                request_id=request_id,
                protocol_version="2026-07-28",
                params={"_meta": {"progressToken": 0}},
            )
            if request_id == 1:
                assert await tool(context, params) == "completed"
            else:
                with pytest.raises(RuntimeError, match="fixture failure"):
                    await tool(context, params)
            old = handled[-1]
            old.next_send = 0
            adapter.emit(old, 2)
            assert not adapter.active
    assert [frame["params"]["progress"] for frame in output.frames] == [1, 1]


def test_suppressed_keeps_wire_quiet() -> None:
    async def exercise() -> None:
        adapter = Adapter("suppressed", "fixture")
        output = Output()
        adapter.output = SimpleNamespace(writer=output)
        adapter.emit(adapter.begin(object(), 1, "mechanics"), 10)
        assert output.frames == []

    asyncio.run(exercise())


def test_wire_requires_correlated_july_discovery_before_status() -> None:
    wire = Wire()
    wire.receive(json.dumps({"id": 1, "method": "initialize"}))
    wire.send(json.dumps({"id": 1, "result": {"protocolVersion": "2025-11-25"}}))
    wire.receive(json.dumps({"id": 2, "method": "tools/list"}))
    wire.send(json.dumps({"id": 2, "result": {"tools": [{"name": "get_status"}]}}))
    assert wire.legacy and not wire.july_discovery
    wire.receive(json.dumps({"id": 3, "method": "tools/list", "params": {"_meta": MODERN_META}}))
    wire.send(
        json.dumps(
            {
                "id": 3,
                "result": {"resultType": "complete", "tools": [{"name": "get_status"}]},
            }
        )
    )
    wire.receive(
        json.dumps(
            {
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_status", "_meta": MODERN_META},
            }
        )
    )
    wire.send(json.dumps({"id": "4", "result": {"resultType": "complete"}}))
    assert not wire.status
    wire.send(
        json.dumps(
            {
                "id": 4,
                "result": {"resultType": "complete", "isError": False, "structuredContent": {}},
            }
        )
    )
    assert wire.status


def test_wire_projects_sensitive_results() -> None:
    wire = Wire(status_only=True, server_version="1.0.0")
    sentinel = "/private/MEASURE_RAW_SENTINEL"
    for number, (method, params, reply) in enumerate(
        (
            (
                "server/discover",
                {},
                {
                    "result": {
                        "supportedVersions": ["2026-07-28", sentinel],
                        "instructions": sentinel,
                        "capabilities": {sentinel: True},
                    }
                },
            ),
            (
                "tools/list",
                {},
                {
                    "result": {
                        "resultType": "complete",
                        "tools": [
                            {
                                "name": "get_status",
                                "description": sentinel,
                                "inputSchema": {sentinel: sentinel},
                            },
                            {"name": "reindex"},
                        ],
                    }
                },
            ),
            (
                "tools/call",
                {"name": "get_status"},
                {
                    "result": {
                        "resultType": "complete",
                        "isError": False,
                        "structuredContent": {"path": sentinel},
                        "content": [{"type": "text", "text": sentinel}],
                        "_meta": {sentinel: sentinel},
                    }
                },
            ),
            (
                "tools/call",
                {"name": "get_status"},
                {
                    "error": {
                        "code": -32603,
                        "message": sentinel,
                        "data": {sentinel: sentinel},
                    }
                },
            ),
            (
                "tools/call",
                {"name": "get_status"},
                {
                    "result": {
                        "isError": False,
                        "structuredContent": {"path": sentinel},
                        "content": [{"type": "text", "text": sentinel}],
                    }
                },
            ),
        ),
        1,
    ):
        meta = {} if number == 5 else MODERN_META
        assert wire.receive(
            json.dumps(
                {
                    "id": number,
                    "method": method,
                    "params": {"_meta": meta, **params},
                }
            )
        ) == (True, None)
        projected = wire.send(json.dumps({"id": number, **reply}))
        assert projected is not None and sentinel not in json.dumps(projected)
        if number == 5:
            assert "resultType" not in projected["result"]
    assert wire.status
    for method in ("resources/read", "tasks/get"):
        allowed, reply = wire.receive(json.dumps({"id": 6, "method": method}))
        assert not allowed and reply["error"]["code"] == -32601
    assert (
        wire.send(json.dumps({"method": "notifications/message", "params": {"data": sentinel}}))
        is None
    )


def sample(arm: str, token: str | None = "int") -> dict:
    return {
        "arm": arm,
        "fixture": "same",
        "july_status": True,
        "work": {
            "ordinal": 1,
            "writer_success": True,
            "cancelled": False,
            "stage_published": True,
            "stage_sha256": "a" * 64,
            "fresh_generation_sha256": "a" * 64,
            "staged_files": 2,
            "fresh_rows": 2,
            "fresh_attributed_rows": 2,
            "writer_started_ns": 500,
            "writer_settled_ns": 900_000_500,
            "token_type": token,
            "synthetic_updates": int(arm == "emitting"),
        },
        "native": {
            "call_ordinal": 1,
            "version": "2.1.331",
            "default_timeout_ms": 1500,
            "effective_timeout_ms": 1500,
            "deadline_mode": "normal",
            "elapsed_ms": 1000,
            "outcome": "completed",
            "visible": "none",
            "reset": "unchanged",
            "token_path": "available",
        },
    }


def test_mechanics_comparison_requires_matched_independent_evidence() -> None:
    base, probe = sample("suppressed"), sample("emitting")
    assert collector.decision(base, probe) == ("decline", "no_native_benefit")
    probe["native"]["visible"] = "advance"
    assert collector.decision(base, probe) == ("adopt", "native_visible_advance")
    probe["work"]["token_type"] = "str"
    assert collector.decision(base, probe)[0] == "open"
    probe["work"]["token_type"] = "int"
    probe["fixture"] = "different"
    assert collector.decision(base, probe)[0] == "open"
    probe["fixture"] = "same"
    probe["native"]["visible"] = "unobserved"
    assert collector.decision(base, probe)[0] == "open"
    base["native"]["effective_timeout_ms"] = None
    assert collector.decision(base, None) == ("open", "native_observer_unavailable")


def test_tokenless_completed_and_timeout_are_different() -> None:
    base = sample("suppressed", None)
    assert collector.decision(base, None) == ("decline", "short_tokenless_completion")
    base["native"]["outcome"] = "timeout"
    assert collector.decision(base, None)[0] == "open"
    probe = sample("suppressed", None)
    for run in (base, probe):
        run["native"].update(outcome="timeout", elapsed_ms=1500, token_path="unavailable")
        run["work"].update(writer_settled_ns=2_000_000_500, cancelled=True)
    assert collector.decision(base, probe) == ("decline", "tokenless_timeout_without_native_path")


def test_native_authorization_defaults_closed(tmp_path) -> None:
    assert collector.authorization(tmp_path, {}) is None
    (tmp_path / "native-authorization.json").write_text("{}")
    with pytest.raises(collector.receipts.ReceiptError):
        collector.authorization(tmp_path, {})


def test_legacy_feasibility_stops_before_any_mutation(tmp_path, monkeypatch) -> None:
    calls = []

    def legacy(_root, _manifest, _auth, label, arm):
        calls.append((label, arm))
        return {"july_discovery": False, "july_status": False, "legacy": True}

    monkeypatch.setattr(collector, "run_arm", legacy)
    monkeypatch.setattr(collector.receipts, "binding", lambda _: {})
    for name in ("july-storage.json", "native-authorization.json"):
        (tmp_path / name).write_text("{}")
    manifest = {
        "measure": {"client": "Claude Code", "reference": "fixture", "operation": "reindex"}
    }
    result = collector.collect_native(tmp_path, manifest, {"version": "2.1.331"})
    assert calls == [("feasibility", "suppressed")]
    assert result["disposition"] == "open"
    assert result["reason"] == "legacy_only"
    assert result["evidence_kind"] == "native_feasibility_attempt"


def test_collection_probes_over_deadline_completion(tmp_path, monkeypatch) -> None:
    calls = []
    baseline = sample("suppressed", None)
    baseline["native"].update(effective_timeout_ms=1000, elapsed_ms=1200)
    baseline["work"]["writer_settled_ns"] = 1_200_000_500

    def run_arm(_root, _manifest, _auth, label, arm):
        calls.append((label, arm))
        if label == "feasibility":
            return {**baseline, "july_discovery": True, "work": None}
        return baseline

    monkeypatch.setattr(collector, "run_arm", run_arm)
    monkeypatch.setattr(collector.receipts, "binding", lambda _: {})
    for name in ("july-storage.json", "native-authorization.json"):
        (tmp_path / name).write_text("{}")
    manifest = {
        "measure": {"client": "Claude Code", "reference": "fixture", "operation": "reindex"}
    }
    result = collector.collect_native(tmp_path, manifest, {"version": "2.1.331"})
    assert calls == [
        ("feasibility", "suppressed"),
        ("baseline", "suppressed"),
        ("probe", "suppressed"),
    ]
    assert result["disposition"] == "open" and result["reason"] == "comparison_inconclusive"


def test_collection_records_malformed_observer(tmp_path, monkeypatch) -> None:
    observer = tmp_path / "observer"
    observer.write_text('#!/bin/sh\nprintf "{" > "$(dirname "$1")/native.json"\n')
    observer.chmod(0o700)
    # Replace only fixture provisioning. The real orchestration invokes and reaps
    # the offline executable and processes its private output.

    def provision(argv, **kwargs):
        if argv[1] == "clone":
            Path(argv[-1]).mkdir()

    observations = []
    read_native = collector.native_observation

    def inspect_observation(path: Path) -> dict:
        observations.append(path.read_text())
        return read_native(path)

    monkeypatch.setattr(collector.subprocess, "run", provision)
    monkeypatch.setattr(collector, "native_observation", inspect_observation)
    monkeypatch.setattr(collector.receipts, "binding", lambda _: {})
    for name in ("july-storage.json", "native-authorization.json"):
        (tmp_path / name).write_text("{}")
    manifest = {
        "source_checkout": str(tmp_path),
        "install_root": str(tmp_path),
        "measure": {"client": "Claude Code", "reference": "fixture", "operation": "reindex"},
    }
    result = collector.collect_native(
        tmp_path,
        manifest,
        {
            "version": "2.1.331",
            "client": "/unused",
            "observer": str(observer),
            "client_argv": ["/unused"],
            "model_authority": "approved_subscription_fixture_only",
            "client_usd": 0,
        },
    )
    assert result["runs"] == {}
    assert observations == ["{"]
    assert result["disposition"] == "open" and result["reason"] == "native_run_interrupted"
    assert not list(tmp_path.glob("feasibility-*"))


def test_offline_collection_skips_version_probe(tmp_path, monkeypatch) -> None:
    tmp_path.chmod(0o700)
    manifest = {
        "measure": {
            "client": "Claude Code",
            "reference": "fixture",
            "operation": "reindex",
            "authority": {"client_usd": 0, "indexer_usd": 0, "native_invocation": False},
        }
    }
    receipts = collector.receipts
    receipts.publish(tmp_path / "july-storage.json", {"captured_ns": 1})
    monkeypatch.setattr(receipts, "preflight", lambda *_: manifest)
    monkeypatch.setattr(receipts, "read_measure_storage", lambda *_: {"captured_ns": 1})
    monkeypatch.setattr(receipts, "binding", lambda _: {})
    argv = [
        "collector",
        "--stage",
        "measure",
        "--manifest",
        str(tmp_path / "run.json"),
        "--root",
        str(tmp_path),
    ]
    probes = []
    monkeypatch.setattr(collector, "client_version", lambda: probes.append("attempt"))
    monkeypatch.setattr(sys, "argv", [*argv, "--offline"])
    assert collector.main() == 0
    original = receipts.read_client_original(tmp_path, manifest)
    assert original["reason"] == "client_version_probe_skipped" and not probes
    monkeypatch.setattr(sys, "argv", argv)
    assert collector.main() == 1
    assert receipts.read_client_original(tmp_path, manifest) == original and not probes
    (tmp_path / "client-progress.json").unlink()
    assert collector.main() == 1 and not probes
    (tmp_path / receipts.CLIENT_MODE).unlink()
    assert collector.main() == 0
    assert (
        receipts.read_client_original(tmp_path, manifest)["reason"] == "client_version_unavailable"
    )
    assert probes == ["attempt"]


def test_collection_mode_across_processes(tmp_path) -> None:
    receipts = collector.receipts
    script = """
import sys
from scripts import collect_mcp_client_progress as collector
manifest = {"measure": {
    "client": "Claude Code", "reference": "fixture", "operation": "reindex",
    "authority": {"client_usd": 0, "indexer_usd": 0, "native_invocation": False},
}}
collector.receipts.preflight = lambda *_: manifest
collector.receipts.read_measure_storage = lambda *_: {"captured_ns": 1}
collector.receipts.binding = lambda _: {}
collector.authorization = lambda *_: {
    "client": "offline-double", "version": "2.1.331",
    "model_authority": "approved_subscription_fixture_only",
}
def client_version(*args):
    if not args:
        print("version-double-entered", flush=True)
        sys.stdin.readline()
    return "2.1.331"
def native(*_):
    print("native-double-entered", flush=True)
    sys.stdin.readline()
    raise AssertionError("interrupted native run unexpectedly continued")
collector.client_version = client_version
collector.collect_native = native
sys.exit(collector.main())
"""

    async def launch(root: Path, mode: str) -> asyncio.subprocess.Process:
        options = {
            "native": [
                "--native-approval-sha256",
                receipts.digest(root / "native-authorization.json"),
            ],
            "offline": ["--offline"],
            "version": [],
        }
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            script,
            "--stage",
            "measure",
            "--manifest",
            str(root / "run.json"),
            "--root",
            str(root),
            *options[mode],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    def fixture(name: str) -> Path:
        root = tmp_path / name
        root.mkdir(mode=0o700)
        receipts.publish(root / "july-storage.json", {"captured_ns": 1})
        receipts.publish(root / "native-authorization.json", {})
        return root

    async def exercise() -> None:
        children = []

        async def start(root: Path, mode: str) -> asyncio.subprocess.Process:
            child = await launch(root, mode)
            children.append(child)
            return child

        try:
            async with asyncio.timeout(25):
                root = fixture("offline-first")
                contenders = await asyncio.gather(start(root, "offline"), start(root, "offline"))
                assert sorted(await asyncio.gather(*(p.wait() for p in contenders))) == [0, 1]
                original = root / "client-progress.json"
                before = original.read_bytes()
                for mode in ("native", "version"):
                    child = await start(root, mode)
                    assert await child.wait() == 1 and not await child.stdout.read()
                assert original.read_bytes() == before
                assert not (root / "native-started.json").exists()

                root = fixture("native-first")
                native = await start(root, "native")
                assert await native.stdout.readline() == b"native-double-entered\n"
                marker = root / "native-started.json"
                before = marker.read_bytes()
                child = await start(root, "offline")
                assert await child.wait() == 1
                native.kill()
                await native.wait()
                for mode in ("offline", "native", "version"):
                    child = await start(root, mode)
                    assert await child.wait() == 1 and not await child.stdout.read()
                assert (
                    marker.read_bytes() == before and not (root / "client-progress.json").exists()
                )
                # Older interrupted collections have only the native-start record.
                (root / receipts.CLIENT_MODE).unlink()
                child = await start(root, "offline")
                assert await child.wait() == 1 and not await child.stdout.read()
                assert marker.read_bytes() == before and not (root / receipts.CLIENT_MODE).exists()

                root = fixture("version-first")
                version = await start(root, "version")
                assert await version.stdout.readline() == b"version-double-entered\n"
                for mode in ("offline", "native"):
                    child = await start(root, mode)
                    assert await child.wait() == 1 and not await child.stdout.read()
                version.stdin.close()
                assert await version.wait() == 0
                assert receipts.load(root / "client-progress.json")["version"] == "2.1.331"
        finally:
            for p in children:
                if p.returncode is None:
                    p.kill()
                    await p.wait()

    asyncio.run(exercise())


def test_native_observer_rejects_raw_output(tmp_path) -> None:
    tmp_path.chmod(0o700)
    path = tmp_path / "native.json"
    collector.receipts.publish(
        path,
        {
            "schema": "mcp_measure_native_observer.v2",
            **sample("suppressed")["native"],
            "arm_id": "a" * 64,
            "call_sha256": None,
            "client_usd": 0,
            "raw_output": "MEASURE_RAW_SENTINEL",
        },
    )
    try:
        with pytest.raises(collector.receipts.ReceiptError):
            collector.native_observation(path)
    finally:
        path.unlink()


@pytest.mark.asyncio
async def test_emitting_real_writer_silences_cancelled_request(repository, monkeypatch) -> None:
    repo, paths, registry, repo_id, _, _ = repository
    for path in paths:
        path.write_text(f"# Updated {path.stem}\n\nMeasurement fixture.\n")
    _commit(repo, "modified measurement fixture")
    release = threading.Event()
    progress = anyio.Event()
    adapter = Adapter("emitting", registry.get(repo_id).name)

    with adapter.install(stdio_runner), monkeypatch.context() as scope, anyio.fail_after(20):
        index = EnhancedDispatcher._index_file_with_lexical_timeout

        def barrier(dispatcher, ctx, path, *args, **kwargs):
            result = index(dispatcher, ctx, path, *args, **kwargs)
            current = adapter.current.get()
            if current and len(current.files) == 1:
                assert release.wait(15)
            elif current:
                adapter.loop.call_soon_threadsafe(adapter.emit, current, len(current.files))
            return result

        scope.setattr(EnhancedDispatcher, "_index_file_with_lexical_timeout", barrier)
        stopped = anyio.Event()
        async with anyio.create_task_group() as tasks:
            async with _recorded_stdio() as (wire, streams, inbound):

                class WireOutput(Output):
                    def write(self, raw: bytes) -> None:
                        wire.frames.append(("out", json.loads(raw)))
                        progress.set()

                adapter.output = SimpleNamespace(writer=WireOutput())
                tasks.start_soon(wire.record)
                tasks.start_soon(_serve, streams, stopped)
                try:
                    await wire.request(
                        10,
                        "tools/call",
                        name="reindex",
                        arguments={"repository": adapter.repository},
                        _meta={**MODERN_META, "progressToken": 0},
                    )
                    await progress.wait()
                    await wire.request(
                        13,
                        "tools/call",
                        name="reindex",
                        arguments={"repository": adapter.repository},
                        _meta=MODERN_META,
                    )
                    await wire.replies[13].wait()
                    assert [frame["result"]["isError"] for frame in wire.responses(13)] == [True]
                    await wire.cancel(10)
                    await wire.request(11, "tools/list")
                    await wire.result(11)
                    assert adapter.requests[0].cancelled
                    adapter.requests[0].next_send = 0
                    await wire.request(
                        14,
                        "tools/call",
                        name="reindex",
                        arguments={"repository": adapter.repository},
                        _meta=MODERN_META,
                    )
                    await wire.replies[14].wait()
                    assert [frame["result"]["isError"] for frame in wire.responses(14)] == [True]
                finally:
                    release.set()
                while adapter.requests[0].settled_ns is None:
                    await anyio.sleep(0.01)
                await wire.request(12, "tools/list")
                await wire.result(12)
                await inbound.aclose()
                await stopped.wait()
            await wire.drained.wait()
    assert wire.responses(10) == []
    (request,) = adapter.requests
    assert request.writer_success and request.stage == request.published
    assert len(request.files) >= 3
    assert [
        frame["params"]["progressToken"]
        for direction, frame in wire.frames
        if direction == "out" and frame.get("method") == "notifications/progress"
    ] == [0]


@pytest.mark.parametrize("arm", ["suppressed", "emitting"])
def test_installed_adapter_mechanics(tmp_path, request, arm: str) -> None:
    """Exercise a real installed writer with an offline fixture driver."""
    install = os.environ.get("MCP_PROTOCOL_INSTALL_ROOT")
    python = (
        os.path.join(install, "venv", "bin", "python")
        if install
        else os.environ.get("MEASURE_MECHANICS_PYTHON")
    )
    if not python:
        pytest.skip("requires installed measurement mechanics interpreter")
    tmp_path.chmod(0o700)
    sink = tmp_path / "mcp_server.log"
    sink.symlink_to(os.devnull)

    def remove_diagnostic_sink() -> None:
        assert sink.is_symlink() and os.readlink(sink) == os.devnull
        sink.unlink()

    request.addfinalizer(remove_diagnostic_sink)
    sentinel = "PROJECTION_INPUT_CANARY"
    private_fixture = tmp_path / sentinel
    private_fixture.mkdir()
    repo = _make_git_repo(private_fixture)
    (repo / "hello.py").unlink()
    for n in range(3):
        (repo / f"file-{n}.md").write_text(f"# Fixture {n}\n\nSome documentation.\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "measure fixture"], cwd=repo, check=True)
    registry = tmp_path / "registry.json"
    env = environment(tmp_path)
    env.pop("MCP_METRICS_PORT")
    env.update(
        {
            "MCP_DEPLOYMENT_PROFILE": "lexical_only",
            "PYTHON_DOTENV_DISABLED": "1",
            "MCP_MAX_PLUGIN_WORKERS": "2",
            "MCP_MAX_MEMORY_MB": "512",
            "OMP_NUM_THREADS": "2",
            "OPENBLAS_NUM_THREADS": "2",
            "RAYON_NUM_THREADS": "2",
        }
    )
    subprocess.run(
        [
            python,
            "-I",
            "-c",
            "from mcp_server.storage.repository_registry import RepositoryRegistry; "
            "import sys; from pathlib import Path; "
            "RepositoryRegistry(Path(sys.argv[1])).register_repository(sys.argv[2], auto_sync=False)",
            str(registry),
            str(repo),
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        umask=0o077,
    )
    registry.chmod(0o600)

    async def launcher(directory: Path) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            python,
            "-I",
            str(collector.LAUNCHER),
            "--arm",
            arm,
            "--registry",
            str(directory / "registry.json"),
            "--repository",
            repo.name,
            "--report",
            str(directory / "backend.json"),
            "--arm-key",
            ("a" if directory == tmp_path else "b") * 64,
            "--require-status",
            cwd=tmp_path,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def exercise() -> None:
        child = await launcher(tmp_path)
        try:
            projected_lines = []

            async def capture_line() -> bytes:
                line = await child.stdout.readline()
                projected_lines.append(line)
                return line

            connection = _ProtocolConnection(
                SimpleNamespace(
                    stdin=child.stdin,
                    stdout=SimpleNamespace(readline=capture_line),
                    pid=child.pid,
                ),
                modern=True,
            )
            discovery, _ = await connection.request("server/discover", {})
            catalog, _ = await connection.request("tools/list", {})
            status = await connection.call("get_status", {}, "success")
            assert status == {"status": "success"}
            assert [tool["name"] for tool in catalog["tools"]] == ["get_status", "reindex"]
            rejected, _ = await connection.request("resources/read", {}, expect_error=True)
            assert rejected == {"code": -32601, "message": "Measurement request rejected"}
            denied_tool, _ = await connection.request(
                "tools/call",
                {
                    "name": "search_code",
                    "arguments": {"query": sentinel},
                },
            )
            assert denied_tool["isError"] is True

            async def send_reindex(*ids: int) -> None:
                for request_id in ids:
                    frame = {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/call",
                        "params": {
                            "name": "reindex",
                            "arguments": {"repository": repo.name},
                            "_meta": {**MODERN_META, "progressToken": 0},
                        },
                    }
                    child.stdin.write(json.dumps(frame).encode() + b"\n")
                await child.stdin.drain()

            await send_reindex(10, 11)
            frames = []
            results = {}
            async with asyncio.timeout(25):
                while len(results) < 2:
                    frame = json.loads(await capture_line())
                    if frame.get("id") in (10, 11):
                        results[frame["id"]] = frame["result"]
                    else:
                        frames.append(frame)
                await send_reindex(12)
                retry = json.loads(await capture_line())
            result = results[10]
            assert results[11]["isError"] is True
            assert retry["id"] == 12 and retry["result"]["isError"] is True
            assert result["resultType"] == "complete"
            assert result.get("isError") is not True, "fixture reindex failed"
            assert result["structuredContent"] == {"status": "success", "mutation_performed": True}
            assert discovery["supportedVersions"] == ["2026-07-28"]
            assert all(os.fsencode(tmp_path) not in line for line in projected_lines)
            assert all(sentinel.encode() not in line for line in projected_lines)
            assert bool(frames) == (arm == "emitting")
            for frame in frames:
                assert frame["method"] == "notifications/progress"
                token = frame["params"]["progressToken"]
                assert type(token) is int and token == 0
            child.stdin.close()
            assert not await asyncio.wait_for(child.stdout.read(), timeout=20)
            assert await asyncio.wait_for(child.wait(), timeout=20) == 0
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()

    async def exercise_shared_arm() -> None:
        shared = tmp_path / "shared-arm"
        shared.mkdir(mode=0o700)
        shared_registry = shared / "registry.json"
        shared_registry.write_bytes(registry.read_bytes())
        shared_registry.chmod(0o600)
        children = []

        async def start() -> _ProtocolConnection:
            child = await launcher(shared)
            children.append(child)
            connection = _ProtocolConnection(child, modern=True)
            await connection.request("server/discover", {})
            await connection.request("tools/list", {})
            assert await connection.call("get_status", {}, "success") == {"status": "success"}
            return connection

        async def reindex(connection: _ProtocolConnection) -> bool:
            result, _ = await connection.request(
                "tools/call",
                {"name": "reindex", "arguments": {"repository": repo.name}},
            )
            return result.get("isError", False)

        try:
            async with asyncio.timeout(35):
                contenders = await asyncio.gather(start(), start())
                results = await asyncio.gather(*(reindex(connection) for connection in contenders))
                assert sorted(results) == [False, True]
                report_path = shared / "backend.json"
                assert not report_path.exists()
                winner, loser = (
                    contenders[results.index(result)].child for result in (False, True)
                )
                loser.stdin.close()
                assert await loser.wait() == 0 and not report_path.exists()
                winner.kill()
                assert await winner.wait() != 0 and not report_path.exists()
                restarted = await start()
                assert await reindex(restarted)
                children[-1].stdin.close()
                assert await children[-1].wait() == 0 and not report_path.exists()
        finally:
            for child in children:
                if child.returncode is None:
                    child.kill()
                    await child.wait()

    asyncio.run(exercise_shared_arm())
    asyncio.run(exercise())
    report = collector.backend_observation(tmp_path / "backend.json", arm)
    assert report["july_discovery"] and report["july_status"]
    (work,) = report["requests"]
    assert work["writer_success"] and work["stage_published"]
    assert work["staged_files"] == work["fresh_rows"] >= 3
    assert work["token_type"] == "int"
    assert work["token_zero"] is True
    assert bool(work["synthetic_updates"]) == (arm == "emitting")
