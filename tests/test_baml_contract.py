"""BAML source, generated SDK and installed bridge must use one exact version."""

import ast
import asyncio
import inspect
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest


def test_baml_generator_runtime_and_generated_client_match():
    root = Path(__file__).resolve().parents[1]
    runtime = version("baml-bridge")
    assert runtime == "0.28.0"
    project = tomllib.loads((root / "pyproject.toml").read_text())
    assert f"baml-bridge=={runtime}" in project["project"]["dependencies"]
    assert tomllib.loads((root / "baml.toml").read_text())["toolchain"]["version"] == runtime
    assert (
        f"BAML generation and runtime are pinned together at {runtime}"
        in (root / "docs/SUPPORT_MATRIX.md").read_text()
    )

    from baml_sdk import SummarizeChunkAlone, SummarizeFileChunks, ai

    assert inspect.iscoroutinefunction(SummarizeChunkAlone)
    assert inspect.iscoroutinefunction(SummarizeFileChunks)
    assert ai.Agent.new_sync().schema_attempts == 1


# baml-bridge 0.21+ records every call under BAML_HOME (~/.baml/btel) and uploads
# the recordings to Boundary when BOUNDARY_API_KEY or a saved login exists. The
# bridge does that I/O natively (Rust), so patching Python's socket module can't
# observe or block it. These probes run in a subprocess with only a fake key,
# point BOUNDARY_API_URL at a loopback listener, and count what reaches it.
_FAKE_BOUNDARY_KEY = "bnd_fake_offline_test_key"

# Import baml_sdk before anything in mcp_server: the default must hold whoever
# initializes the runtime first.
_RECORDING_PROBE = r"""
import os

from baml_sdk import (
    SummarizeChunkAlone_spec_sync,
    SummaryDecisionClient_sync,
    DecideSummaryOne_spec_sync,
    DecideSummaryFour_spec_sync,
)

import mcp_server.indexing.summarization  # noqa: F401

os.environ["CEREBRAS_API_KEY"] = "dummy-offline"
spec = SummarizeChunkAlone_spec_sync(
    language="python",
    symbol="f",
    line_start=1,
    line_end=1,
    content="def f(): return 1",
    parent_context="",
    file_context="",
)
assert spec.build_request_sync().url == "https://api.cerebras.ai/v1/chat/completions"
os.environ["TYPESAFE_API_KEY"] = "dummy-offline"
client = SummaryDecisionClient_sync(200)
assert client.capture_wire is False
for render in (DecideSummaryOne_spec_sync, DecideSummaryFour_spec_sync):
    request = render("synthetic evidence", client).build_request_sync()
    assert request.url == "https://api.typesafe.ai/v1/systemone"
"""


class _LoopbackBoundary:
    """Loopback stand-in for the Boundary API that counts accepted connections."""

    def __init__(self):
        self.connections = 0
        self._server = socket.create_server(("127.0.0.1", 0))
        self._server.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self._server.getsockname()[1]

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except TimeoutError, OSError:
                continue
            self.connections += 1
            with conn:
                conn.settimeout(2)
                try:
                    conn.recv(65536)
                    conn.sendall(
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                except OSError:
                    pass

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)
        self._server.close()


def _run_recording_probe(tmp_path, telemetry, *, boundary_key=_FAKE_BOUNDARY_KEY):
    """Return (connections to the fake Boundary API, files under the probe HOME)."""
    root = Path(__file__).resolve().parents[1]
    home = tmp_path / "home"
    home.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "MCP_BAML_TELEMETRY" and not key.startswith(("BAML_", "BOUNDARY_"))
    }
    env.update(HOME=str(home), BAML_HOME=str(home / ".baml"), DO_NOT_TRACK="1")
    # Ambient upstream settings must neither enable recording nor block opt-in.
    env["BAML_TELEMETRY"] = "off" if telemetry in ("low", "medium", "high") else "high"
    if telemetry is not None:
        env["MCP_BAML_TELEMETRY"] = telemetry
    with _LoopbackBoundary() as boundary:
        env["BOUNDARY_API_URL"] = boundary.url
        if boundary_key is not None:
            env["BOUNDARY_API_KEY"] = boundary_key
        subprocess.run(
            [sys.executable, "-c", _RECORDING_PROBE],
            cwd=root,
            env=env,
            check=True,
            timeout=120,
        )
        # Uploads flush when the bridge shuts down at interpreter exit.
        time.sleep(0.5)
    files = sorted(str(path.relative_to(home)) for path in home.rglob("*") if path.is_file())
    return boundary.connections, files


def test_generated_sdk_bakes_recording_off_and_binds_mcp_variable():
    """The SDK's own default is off; only MCP_BAML_TELEMETRY can raise it."""
    root = Path(__file__).resolve().parents[1]
    module = ast.parse((root / "baml_sdk/_inlinedbaml.py").read_text())
    embedded = next(
        node.value.value
        for node in module.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "EMBEDDED_BAML_TOML"
    )
    codegen = tomllib.loads(embedded)["__baml_codegen"]
    assert codegen["toolchain"]["version"] == version("baml-bridge")
    telemetry = codegen["telemetry"]
    assert telemetry["recording_level"] == "off"
    assert telemetry["recording_level_envvar"] == "MCP_BAML_TELEMETRY"
    assert telemetry["destination_overrides"] == {"kind": "default"}
    assert "embedded" not in telemetry


@pytest.mark.parametrize(
    "telemetry",
    [None, "", "   \t", "off", "OFF", "false", "true"],
    ids=["unset", "blank", "whitespace", "off", "OFF", "false", "true"],
)
def test_baml_records_and_uploads_nothing_by_default(tmp_path, telemetry):
    connections, files = _run_recording_probe(tmp_path, telemetry)
    assert connections == 0
    assert files == []


def test_baml_upload_probe_sees_explicit_opt_in(tmp_path):
    """Positive control: the probe can observe an upload, so 0 above is real."""
    connections, _files = _run_recording_probe(tmp_path, "medium")
    assert connections > 0


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_baml_local_recording_probe_sees_explicit_opt_in(tmp_path, level):
    """Positive control without a key: recordings land under BAML_HOME."""
    _connections, files = _run_recording_probe(tmp_path, level, boundary_key=None)
    assert [path for path in files if "btel" in path]


def test_baml_regeneration_and_formatting_are_reproducible(tmp_path):
    root = Path(__file__).resolve().parents[1]
    toolchain = os.environ.get("BAML_TOOLCHAIN") or shutil.which("baml")
    if not toolchain:
        if os.environ.get("BAML_REQUIRE_REGEN") == "1":
            pytest.fail("BAML 0.28.0 toolchain is required by the release gate")
        pytest.skip("matching BAML 0.28.0 toolchain is not installed")
    checked = subprocess.run(
        [toolchain, "--version"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        env={**os.environ, "DO_NOT_TRACK": "1"},
    )
    if checked.stdout.strip().rpartition(" ")[2] != version("baml-bridge"):
        if os.environ.get("BAML_REQUIRE_REGEN") == "1":
            pytest.fail("BAML 0.28.0 toolchain is required by the release gate")
        pytest.skip("matching BAML 0.28.0 toolchain is not installed")

    shutil.copytree(root / "baml_src", tmp_path / "baml_src")
    (tmp_path / "scripts").mkdir()
    shutil.copy2(root / "scripts/generate_baml_sdk.py", tmp_path / "scripts")
    shutil.copy2(root / "baml.toml", tmp_path / "baml.toml")
    subprocess.run(
        [sys.executable, str(tmp_path / "scripts/generate_baml_sdk.py")],
        cwd=tmp_path,
        env={**os.environ, "BAML_TOOLCHAIN": toolchain},
        check=True,
        capture_output=True,
        timeout=120,
    )
    expected = {
        path.relative_to(root / "baml_sdk"): path.read_bytes()
        for path in (root / "baml_sdk").rglob("*")
        if path.is_file()
        and (path.suffix in {".py", ".pyi"} or path.name in {".gitignore", "py.typed"})
    }
    observed = {
        path.relative_to(tmp_path / "baml_sdk"): path.read_bytes()
        for path in (tmp_path / "baml_sdk").rglob("*")
        if path.is_file()
        and (path.suffix in {".py", ".pyi"} or path.name in {".gitignore", "py.typed"})
    }
    assert observed == expected

    # A mismatched project pin must fail before removing the generated package.
    (tmp_path / "baml.toml").write_text('[toolchain]\nversion = "0.28.1-nightly"\n')
    rejected = subprocess.run(
        [sys.executable, str(tmp_path / "scripts/generate_baml_sdk.py")],
        cwd=tmp_path,
        env={**os.environ, "BAML_TOOLCHAIN": toolchain},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rejected.returncode != 0
    assert "BAML toolchain 0.28.1-nightly required" in rejected.stderr
    assert (tmp_path / "baml_sdk/__init__.py").read_bytes() == expected[Path("__init__.py")]


@pytest.mark.parametrize("count", [1, 4])
def test_jev_rendered_summary_contract(count, monkeypatch):
    import baml_sdk as sdk

    monkeypatch.setenv("TYPESAFE_API_KEY", "offline-only")
    client = sdk.SummaryDecisionClient_sync(427)
    assert client.capture_wire is False and client.long_context is False
    assert client.timeout.to_milliseconds_sync() == 427
    assert client.headers is None
    assert client.api_key.name == "TYPESAFE_API_KEY"
    spec = sdk.DecideSummaryOne_spec_sync if count == 1 else sdk.DecideSummaryFour_spec_sync
    state = json.dumps(
        {
            "file_content": "UNIQUE_SNAPSHOT",
            "slots": {f"slot_{i}": {"symbol": f"symbol_{i}"} for i in range(1, count + 1)},
        }
    )
    request = spec(state, client).build_request_sync()
    assert request.method == "POST"
    assert request.url == "https://api.typesafe.ai/v1/systemone"
    assert request.body.count("UNIQUE_SNAPSHOT") == 1
    body = json.loads(request.body)
    assert body["model"] == "jev-latest" and body["state"] == state
    assert list(body["questions"]) == [
        f"slot_{i}.{name}"
        for i in range(1, count + 1)
        for name in ("self_describing", "cosmetic_diff")
    ]
    for key, question in body["questions"].items():
        assert question["type"] == "noul"
        slot, predicate = key.split(".")
        expected = "Is" if predicate == "self_describing" else "Does"
        assert f"{key}: {expected} {slot} " in question["instructions"]


@pytest.fixture
def shadow_request(monkeypatch):
    from mcp_server.indexing.decision_policy import SummarySlot

    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "shadow")
    monkeypatch.setenv("MCP_SUMMARY_DECISION_PROVIDER", "typesafeai")
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "commercial")
    monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "1")
    monkeypatch.setenv("TYPESAFE_API_KEY", "offline-only")
    return dict(
        language="python",
        file_content="SYNTHETIC_PRIVATE = 1\nB = 2\nC = 3\nD = 4",
        slots=[
            SummarySlot(f"private-id-{i}", name, i, i, "container", "prior" if i == 2 else None)
            for i, name in enumerate(("SYNTHETIC_PRIVATE", "B", "C", "D"), 1)
        ],
        deadline=time.monotonic() + 5,
    )


@pytest.mark.parametrize(
    "count,case",
    [
        (1, "ok"),
        (4, "ok"),
        (4, "missing"),
        (4, "wrong_type"),
        (1, "range"),
        (1, "boolean"),
        (1, "malformed"),
        (1, "unavailable"),
        (1, "timeout"),
    ],
)
async def test_jev_loopback_decodes_atomically(
    shadow_request, monkeypatch, count, case, caplog, capfd
):
    import baml_sdk as sdk
    from mcp_server.indexing.decision_policy import Probabilities, decide_summary

    requests = []
    done = asyncio.Event()

    async def respond(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                line.split(b":")[1]
                for line in headers.lower().splitlines()
                if line.startswith(b"content-length:")
            )
            body = json.loads(await reader.readexactly(int(length)))
            requests.append((headers.splitlines()[0], body))
            if case == "timeout":
                await reader.read()
                return
            answers = {
                key: {"type": "noul", "noul": (i + 1) / 10}
                for i, key in enumerate(body["questions"])
            }
            # An extra answer cannot supply a missing slot or create a target.
            answers["slot_9.self_describing"] = {"type": "noul", "noul": 1.0}
            if case == "missing":
                del answers["slot_4.cosmetic_diff"]
            if case == "wrong_type":
                answers["slot_2.cosmetic_diff"] = {"type": "choice", "choice": "yes"}
            if case in ("range", "boolean"):
                answers["slot_1.self_describing"]["noul"] = 1.01 if case == "range" else True
            data = json.dumps({"answers": answers}).encode()
            if case in ("malformed", "unavailable"):
                data = b"PRIVATE_RAW_ERROR"
            status = b"503 Service Unavailable" if case == "unavailable" else b"200 OK"
            writer.write(
                b"HTTP/1.1 " + status + b"\r\nContent-Type: application/json\r\n"
                b"Connection: close\r\n\r\n" + data
            )
            await writer.drain()
        finally:
            writer.close()
            done.set()

    construct = sdk.SummaryDecisionClient
    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        async def loopback(ms, *, _baml):
            assert 0 < ms <= 2000 and _baml["timeout_ms"] == ms
            client = await construct(ms, _baml=_baml)
            assert not client.capture_wire
            return client.model_copy(update={"base_url": f"http://127.0.0.1:{port}/v1"})

        monkeypatch.setattr(sdk, "SummaryDecisionClient", loopback)
        shadow_request["slots"] = shadow_request["slots"][:count]
        if case == "timeout":
            shadow_request["deadline"] = time.monotonic() + 0.25
        decision = await asyncio.wait_for(decide_summary(**shadow_request), 3)
        assert decision.attempted
        await asyncio.wait_for(done.wait(), 1)

    assert len(requests) == 1
    path, body = requests[0]
    assert path == b"POST /v1/systemone HTTP/1.1"
    state = json.loads(body["state"])
    assert state["file_content"] == shadow_request["file_content"]
    assert "private-id" not in body["state"]
    assert len(state["slots"]) == count
    if count == 4:
        assert state["slots"]["slot_2"] == dict(
            symbol="B", line_start=2, line_end=2, parent="container", prior_diff="prior"
        )
    assert not decision.can_enforce
    if case == "ok":
        assert decision.reason == "ok"
        assert decision.scores == tuple(
            (f"private-id-{i}", Probabilities((2 * i - 1) / 10, 2 * i / 10))
            for i in range(1, count + 1)
        )
    else:
        assert not decision.scores
        assert decision.reason == (
            case if case in {"timeout", "unavailable"} else "invalid_response"
        )
    out, err = capfd.readouterr()
    for private in ("SYNTHETIC_PRIVATE", "offline-only", "PRIVATE_RAW_ERROR", "private-id"):
        assert private not in repr(decision) + caplog.text + out + err


@pytest.mark.parametrize(
    "case",
    [
        "missing_credential",
        "cancelled",
        "expired",
        "uncalibrated",
        "wrong_layout",
        "wrong_shape",
        "duplicate",
        "overlap",
        "unsupported",
        "empty",
        "oversized",
        "tail",
        "invalid_span",
    ],
)
async def test_jev_skips_before_construction(shadow_request, monkeypatch, case):
    from dataclasses import replace

    import baml_sdk
    from mcp_server.indexing import decision_policy as policy

    async def forbidden(*args, **kwargs):
        pytest.fail("unexpected construction or send")

    monkeypatch.setattr(baml_sdk, "SummaryDecisionClient", forbidden)
    slots = shadow_request["slots"]
    reason = "invalid_context"
    if case == "missing_credential":
        monkeypatch.setenv("TYPESAFE_API_KEY", "   ")
        reason = case
    elif case == "cancelled":
        shadow_request["cancel_check"] = lambda: True
        reason = case
    elif case == "expired":
        shadow_request["deadline"] = time.monotonic()
        reason = "timeout"
    elif case in ("uncalibrated", "wrong_layout", "wrong_shape"):
        monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "enforce")
        reason = "uncalibrated"
        if case != "uncalibrated":
            shadow_request["fixture"] = policy.SummaryFixture(
                "changed" if case == "wrong_layout" else policy.SUMMARY_LAYOUT,
                {1 if case == "wrong_shape" else 4: policy.Probabilities(0.98, 0.99)},
                forbidden,
            )
    elif case == "duplicate":
        slots[-1] = replace(slots[-1], chunk_id=slots[0].chunk_id)
    elif case == "overlap":
        slots[0] = replace(slots[0], line_end=2)
    elif case == "unsupported":
        shadow_request["language"] = "unknown"
    elif case == "empty":
        shadow_request["file_content"] = ""
    elif case == "oversized":
        slots[0] = replace(slots[0], prior_diff="é" * 32768)
    elif case == "tail":
        slots.pop()
    elif case == "invalid_span":
        slots[0] = replace(slots[0], line_start=0)

    assert await policy.decide_summary(**shadow_request) == policy.SummaryDecision(reason)


@pytest.mark.parametrize("case", ["revoked", "switched", "cancelled", "constructor_error"])
async def test_jev_rechecks_after_construction(shadow_request, monkeypatch, case, caplog):
    import baml_sdk
    from mcp_server.indexing import decision_policy as policy

    cancelled = False

    async def construct(*args, **kwargs):
        nonlocal cancelled
        if case == "revoked":
            monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS")
        elif case == "switched":
            monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "enforce")
        elif case == "cancelled":
            cancelled = True
        else:
            raise RuntimeError("PRIVATE_FAILURE")

    async def forbidden(*args, **kwargs):
        pytest.fail("unexpected send")

    monkeypatch.setattr(baml_sdk, "SummaryDecisionClient", construct)
    monkeypatch.setattr(baml_sdk, "DecideSummaryFour", forbidden)
    decision = await policy.decide_summary(**shadow_request, cancel_check=lambda: cancelled)
    reason = {"cancelled": "cancelled", "constructor_error": "unavailable"}.get(case, "denied")
    assert decision == policy.SummaryDecision(reason)
    assert "PRIVATE_FAILURE" not in caplog.text


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
@pytest.mark.parametrize("count", [1, 4])
async def test_jev_offline_calibration_is_shape_specific(shadow_request, monkeypatch, mode, count):
    from mcp_server.indexing import decision_policy as policy

    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    monkeypatch.delenv("TYPESAFE_API_KEY")
    slots = shadow_request["slots"]
    del slots[count:]
    expected = tuple(slot.chunk_id for slot in slots)
    calls = []

    async def predict(state):
        calls.append(json.loads(state))
        slots.clear()
        await asyncio.sleep(0)
        return {
            f"slot_{i}": {"self_describing": 0.999, "cosmetic_diff": 0.2}
            for i in range(1, count + 1)
        }

    thresholds = {1: policy.Probabilities(0.98, 0.99), 4: policy.Probabilities(0.97, 0.995)}
    fixture = policy.SummaryFixture(policy.SUMMARY_LAYOUT, thresholds, predict)
    decision = await policy.decide_summary(**shadow_request, fixture=fixture)
    assert len(calls) == 1 and len(calls[0]["slots"]) == count
    assert decision.reason == "ok" and decision.attempted
    assert decision.thresholds == thresholds[count]
    assert decision.can_enforce is (mode == "enforce")
    assert decision.scores == tuple((key, policy.Probabilities(0.999, 0.2)) for key in expected)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.1, 1.01, False, "0.97", None])
async def test_jev_fixture_rejects_whole_invalid_batch(shadow_request, monkeypatch, bad):
    from mcp_server.indexing import decision_policy as policy

    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "enforce")

    async def predict(state):
        return {
            key: {"self_describing": 0.999, "cosmetic_diff": bad if key == "slot_4" else 0.001}
            for key in json.loads(state)["slots"]
        }

    fixture = policy.SummaryFixture(
        policy.SUMMARY_LAYOUT, {4: policy.Probabilities(0.98, 0.99)}, predict
    )
    decision = await policy.decide_summary(**shadow_request, fixture=fixture)
    assert decision == policy.SummaryDecision("invalid_response", attempted=True)


async def test_jev_revocation_at_credential_lookup_prevents_construction(
    shadow_request, monkeypatch
):
    import baml_sdk
    from mcp_server.indexing import decision_policy as policy

    original_get = os.environ.get

    def revoke_on_lookup(name, *args):
        if name == "TYPESAFE_API_KEY":
            monkeypatch.setenv("MCP_SUMMARY_DECISION_PROVIDER", "other")
        return original_get(name, *args)

    async def forbidden(*args, **kwargs):
        pytest.fail("constructed after provider approval was revoked")

    monkeypatch.setattr(os.environ, "get", revoke_on_lookup)
    monkeypatch.setattr(baml_sdk, "SummaryDecisionClient", forbidden)
    assert await policy.decide_summary(**shadow_request) == policy.SummaryDecision("denied")


@pytest.mark.parametrize("case", ["cancel_check", "caller_cancel", "revoked"])
async def test_jev_pending_decision_discards_late_scores(shadow_request, monkeypatch, case):
    from mcp_server.indexing import decision_policy as policy

    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "enforce")
    cancelled = False

    async def predict(state):
        nonlocal cancelled
        await asyncio.sleep(0)
        if case == "caller_cancel":
            raise asyncio.CancelledError
        if case == "cancel_check":
            cancelled = True
        else:
            monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
        return {
            key: {"self_describing": 0.999, "cosmetic_diff": 0.999}
            for key in json.loads(state)["slots"]
        }

    fixture = policy.SummaryFixture(
        policy.SUMMARY_LAYOUT, {4: policy.Probabilities(0.98, 0.99)}, predict
    )
    pending = policy.decide_summary(
        **shadow_request, fixture=fixture, cancel_check=lambda: cancelled
    )
    if case == "caller_cancel":
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        reason = "cancelled" if case == "cancel_check" else "denied"
        assert await pending == policy.SummaryDecision(reason, attempted=True)
