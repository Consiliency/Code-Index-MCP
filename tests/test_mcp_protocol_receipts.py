"""Independent negative fixtures for the WIRE receipt verifier."""

from __future__ import annotations

import copy
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import protocol_receipts as receipts


def test_wire_receipt_controls(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    root.chmod(0o700)
    install = root / "install"
    install.mkdir(mode=0o700)
    (install / "wheel").mkdir(mode=0o700)
    wheel = install / "wheel" / "fixture.whl"
    wheel.write_bytes(b"isolated checker control")
    wheel.chmod(0o600)
    entrypoint = install / "venv/bin/index-it-mcp"
    entrypoint.parent.mkdir(parents=True)
    entrypoint.touch()
    entrypoint.chmod(0o700)
    constraints = install / "constraints.txt"
    constraints.touch(mode=0o600)

    revision = receipts.git_revision(Path(receipts.__file__).resolve().parents[1])
    manifest = {
        "schema": "mcp_protocol_run.v1",
        "phase": "WIRE",
        "nonce": "a" * 32,
        "owner": os.getuid(),
        "authority": "disposable_local_fixture",
        "verifier_revision": revision,
        "source_revision": "b" * 40,
        "lock_sha256": "c" * 64,
        "fixture_sha256": "d" * 64,
        "config_sha256": "e" * 64,
        "wheel": str(wheel),
        "wheel_sha256": receipts.digest(wheel),
        "install_root": str(install),
        "verifier_python": sys.executable,
        "caps": {"workers": 2, "memory_bytes": 536870912},
        "scenarios": {kind: list(ids) for kind, ids in receipts.SCENARIOS.items()},
    }
    path = root / "run.json"
    receipts.publish(path, manifest)
    receipts.publish(
        install / "install.json",
        {
            "wheel": str(wheel),
            "wheel_sha256": manifest["wheel_sha256"],
            "source_revision": manifest["source_revision"],
            "lock_sha256": manifest["lock_sha256"],
            "entrypoint": str(entrypoint),
            "entrypoint_sha256": receipts.digest(entrypoint),
            "constraints_sha256": receipts.digest(constraints),
            "python": str(entrypoint.parent / "python"),
            "dependencies": {},
        },
    )
    # This fixture controls the checker. Physical package validation runs in packaged replay.
    monkeypatch.setattr(receipts, "verify_install_files", lambda *_: {})
    for key, value in {
        "EVIDENCE_ROOT": str(root),
        "RUN_MANIFEST": str(path),
        "WHEEL": str(wheel),
        "WHEEL_SHA256": manifest["wheel_sha256"],
        "INSTALL_ROOT": str(install),
        "VERIFIER_PYTHON": sys.executable,
    }.items():
        monkeypatch.setenv("MCP_PROTOCOL_" + key, value)
    assert receipts.preflight(path, root) == manifest

    wire = {
        "schema": "mcp_protocol_wire.v1",
        "binding": receipts.binding(manifest),
        "started_ns": 1,
        "elapsed_ns": 1,
        "sessions": {},
        "witnesses": {
            "sibling_common_dir": True,
            "default_ready_after_sibling": True,
            "transition_states": ["missing_index", "missing_index", "ready"],
            "mutation_equivalent": True,
            "wrong_interpreter": "identity_prefix",
            "missing_cap": "identity_caps",
        },
        "cases": [
            {
                "case_id": name,
                "evidence_kind": "packaged_stdio",
                "protocol": "2025-11-25" if session == "november" else "2026-07-28",
                "session": session,
                "frames": [index for index, _ in frames],
            }
            for name, (session, frames) in receipts.WIRE_CASES.items()
        ],
    }

    def identity(pid):
        return {
            "origin": "retained_venv",
            "python": [3, 14, 0],
            "versions": {"index-it-mcp": "1.6.0", "mcp": "2.3.0", "mcp-types": "2.3.0"},
            "workers": 2,
            "memory_bytes": 536870912,
            "pid": pid,
            "rss_bytes": 1024,
        }

    wire["probe"] = identity(1)
    for pid, (label, methods) in enumerate(receipts.SESSION_METHODS.items(), 2):
        frames = []
        outcomes = iter(receipts.TOOL_OUTCOMES[label])
        operations = iter(receipts.TOOL_OPERATIONS[label])
        for seq, method in enumerate(methods, 1):
            frame = {
                "method": method,
                "operation": next(operations) if method == "tools/call" else method,
                "mode": "sync",
                "variant": "obsolete_task" if (label, seq) == ("mutations", 3) else "ordinary",
                "commit_count": int(
                    (label, seq) in {("transitions", 10), ("mutations", 1), ("mutations", 3)}
                ),
                "sent": seq,
                "pid": pid,
                "received": seq,
                "elapsed_ns": 1,
            }
            shape = {"identity_matches": True}
            if label != "november":
                shape.update(resultType="complete", ttlMs=0, cacheScope="private")
            envelope, outcome = "rpc_result", "success"
            if label == "retry" and seq == 1:
                envelope, outcome = "rpc_error", "unsupported_version"
                shape = {"code": -32022, "request_matches": True, "supports_july": True}
            elif method == "notifications/initialized":
                envelope, outcome, shape = "notification", "sent", {}
                frame["received"] = None
            elif method == "initialize":
                shape["negotiated"] = "2025-11-25"
            elif method == "tools/list":
                shape["tools"] = list(receipts.CATALOG)
            elif method == "server/discover":
                shape.update(
                    versions=["2026-07-28"], capabilities={"tools": {"listChanged": False}}
                )
            else:
                envelope, outcome = "tool_result", next(outcomes)
                shape = {
                    "isError": outcome in {"handshake_required", "index_unavailable"},
                    "text": "json",
                    "structured": True,
                }
            frames.append(
                {
                    **frame,
                    "envelope": envelope,
                    "outcome": outcome,
                    "outcome_id": receipts.outcome_id("WIRE", frame["operation"], "sync", outcome),
                    "shape": shape,
                    "sha256": receipts.projection_digest(shape),
                }
            )
        wire["sessions"][label] = {
            "identity": identity(pid),
            "frames": frames,
            "exit_code": 0,
            "stderr_lines": 1,
            "reported_evictions": 0,
            "stderr_control_seen": label == "first_call",
            "backend_peak_rss": 1024,
            "worker_tree_peak_rss": 0,
        }
    wire_path = root / "wire.json"
    receipts.publish(wire_path, wire)
    receipts.verify_wire(root, manifest)

    for target, key, value, reason in [
        (("probe",), "python", [3, 13, 5], "identity_python"),
        (("probe", "versions"), "mcp", "1.27.0", "identity_sdk"),
        (("probe",), "origin", "checkout", "identity_origin"),
        (("sessions", "first_call", "identity"), "workers", None, "identity_caps"),
        (("binding",), "nonce", "f" * 32, "wire_binding"),
        (("binding",), "wheel_sha256", "f" * 64, "wire_binding"),
        (("cases", 5), "evidence_kind", "synthetic_peer", "wire_case_binding"),
        (("sessions", "retry", "frames", 1), "received", 1, "frame_correlation"),
        (("sessions", "retry", "frames", 1), "pid", 9999, "frame_boot_identity"),
        (("sessions", "first_call", "frames", 0), "method", "server/discover", "frame_sequence"),
        (("sessions", "fresh_auth", "frames", 0), "outcome", "success", "tool_shape"),
        (
            ("sessions", "retry", "frames", 1, "shape"),
            "cacheScope",
            "WIRE_VALUE_SENTINEL",
            "catalog_shape",
        ),
        (("sessions", "retry", "frames", 1), "WIRE_KEY_SENTINEL", True, "unexpected_keys"),
        (
            ("sessions", "transitions"),
            "frames",
            wire["sessions"]["transitions"]["frames"][:7]
            + wire["sessions"]["transitions"]["frames"][9:],
            "transitions_frame_count",
        ),
    ]:
        altered = copy.deepcopy(wire)
        parent = altered
        for component in target:
            parent = parent[component]
        if value is None:
            del parent[key]
            reason = "unexpected_keys"
        else:
            parent[key] = value
        wire_path.unlink()
        receipts.publish(wire_path, altered)
        with pytest.raises(receipts.ReceiptError, match=f"^{reason}$"):
            receipts.verify_wire(root, manifest)

    wire_path.unlink()
    with pytest.raises(receipts.ReceiptError, match="^missing_wire$"):
        receipts.verify_wire(root, manifest)
    wire_path.symlink_to(path)
    with pytest.raises(receipts.ReceiptError, match="^unsafe_path$"):
        receipts.verify_wire(root, manifest)
    with pytest.raises(receipts.ReceiptError, match="^stale_destination$"):
        receipts.publish(wire_path, wire)
    wire_path.unlink()
    os.link(path, wire_path)
    with pytest.raises(receipts.ReceiptError, match="^unsafe_owner_or_link$"):
        receipts.verify_wire(root, manifest)
    wire_path.unlink()
    wheel.write_bytes(b"stale")
    with pytest.raises(receipts.ReceiptError, match="^wheel_digest$"):
        receipts.preflight(path, root)
    wheel.unlink()
    with pytest.raises(receipts.ReceiptError, match="^missing_wheel$"):
        receipts.preflight(path, root)

    def observation_for(case):
        if case == "development_child_identity":
            return {
                "origin": "development_checkout",
                "python": [3, 14, 0],
                "versions": {"index-it-mcp": "1.6.0", "mcp": "2.3.0", "mcp-types": "2.3.0"},
                "workers": 2,
                "memory_bytes": 536870912,
            }
        if case == "retry_version_error":
            return {
                "methods": ["server/discover", "server/discover"],
                "offers": ["2099-01-01", "2026-07-28"],
            }
        if case in {"fallback_legacy_reply", "fallback_timeout"}:
            return {
                "methods": ["server/discover", "initialize", "notifications/initialized"],
                "offers": ["2026-07-28"],
            }
        era = case.removeprefix("legacy_")
        if era not in receipts.LEGACY:
            return None
        return {
            "offered": era,
            "negotiated": era,
            "frames": [
                {
                    "method": method,
                    "sent": index,
                    "received": index,
                    "objects": {
                        path: {
                            "keys": sorted(keys),
                            "null": ["value"] if path == "result.structuredContent" else [],
                        }
                        for path, keys in receipts.legacy_frame_schema(index).items()
                    },
                    "envelope": "tool_result" if index in {3, 8} else "rpc_result",
                    "text_sha256": (
                        receipts.projection_digest({"value": None}) if index in {3, 8} else None
                    ),
                }
                for index, method in enumerate(receipts.LEGACY_METHODS, 1)
            ],
        }

    reports = [
        {
            "case_id": case,
            "evidence_kind": kind,
            "nodeid": node,
            "selected": True,
            "outcome": "passed",
            "polarity": "negative_control" if kind == "checker_control" else "positive",
            "observation": observation_for(case),
        }
        for kind, cases in receipts.TESTS.items()
        for case, node in cases.items()
    ]
    report = {
        "schema": "mcp_protocol_pytest.v1",
        "binding": receipts.binding(manifest),
        "cases": reports,
    }
    report_path = root / "pytest-controls.json"
    receipts.publish(report_path, report)
    receipts.verify_pytest(root, manifest)
    for mutation, reason in [
        (lambda cases: cases.pop(), "pytest_missing_cases"),
        (lambda cases: cases[0].update(selected=False), "pytest_outcome"),
        (lambda cases: cases[0].update(outcome="skipped"), "pytest_outcome"),
    ]:
        changed = copy.deepcopy(report)
        mutation(changed["cases"])
        report_path.unlink()
        receipts.publish(report_path, changed)
        with pytest.raises(receipts.ReceiptError, match=f"^{reason}$"):
            receipts.verify_pytest(root, manifest)

    for mutate, reason in [
        (lambda record: record.update(negotiated="2025-11-25"), "legacy_revision"),
        (lambda record: record["frames"][0].update(received=2), "legacy_correlation"),
        (
            lambda record: record["frames"][2]["objects"]["result.structuredContent"].update(
                null=[]
            ),
            "legacy_inventory",
        ),
        (
            lambda record: record["frames"][2].update(text_sha256=receipts.projection_digest({})),
            "legacy_text",
        ),
        (lambda record: record["frames"][5].update(envelope="tool_result"), "legacy_envelope"),
    ]:
        era = "2024-11-05"
        observation = observation_for(f"legacy_{era}")
        mutate(observation)
        with pytest.raises(receipts.ReceiptError, match=f"^{reason}$"):
            receipts.verify_legacy_inventory(observation, era)

    # Exercise both outcomes in a child pytest invocation. Only the fixture
    # marker and projected metadata may survive its assertion and log output.
    test_dir = root / "tests"
    test_dir.mkdir(mode=0o700)
    test_file = test_dir / "test_mcp2_stdio_wire.py"
    test_file.write_text(
        "import logging, os\n"
        "from pathlib import Path\n"
        "def test_legacy_unknown_offer():\n"
        "    Path('injection-reached').touch()\n"
        "    logging.error('WIRE_PYTEST_LOG_SENTINEL')\n"
        "    assert os.environ['WIRE_TEST_POLARITY'] == 'pass', 'WIRE_PYTEST_ASSERT_SENTINEL'\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(receipts.__file__).resolve().parents[1]),
        "PYTEST_ADDOPTS": "",
        "PYTEST_PLUGINS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    for polarity, outcome, status in (("pass", "passed", 0), ("fail", "failed", 1)):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-o",
                "log_cli=false",
                "--tb=no",
                "--show-capture=no",
                "-p",
                "tests.mcp_protocol_case_report",
                "-q",
                "tests/test_mcp2_stdio_wire.py",
            ],
            cwd=root,
            env={**env, "WIRE_TEST_POLARITY": polarity},
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == status
        marker = root / "injection-reached"
        assert marker.exists()
        marker.unlink()
        (invocation,) = (item for item in root.glob("pytest-*.json") if item != report_path)
        receipt = receipts.load(invocation)
        assert receipt["cases"][0]["outcome"] == outcome
        for output in (result.stdout, result.stderr, invocation.read_bytes()):
            assert b"WIRE_PYTEST_" not in output
        invocation.unlink()

    monkeypatch.syspath_prepend(str(Path(receipts.__file__).resolve().parent))
    asyncio.run(_reject_contaminated_raw_catalog())


async def _reject_contaminated_raw_catalog():
    from installed_runtime_smoke import _ProtocolConnection
    from importlib.metadata import version

    class Writer:
        def __init__(self):
            self.messages = []

        def write(self, data):
            self.messages.append(json.loads(data))

        async def drain(self):
            pass

    good = {
        "supportedVersions": ["2026-07-28"],
        "capabilities": {"tools": {"listChanged": False}},
        "resultType": "complete",
        "ttlMs": 0,
        "cacheScope": "private",
        "instructions": "fixture catalog",
        "_meta": {
            "io.modelcontextprotocol/serverInfo": {
                "name": "code-index-mcp-fast-search",
                "version": version("index-it-mcp"),
            }
        },
    }
    for value, accepted in (
        (good, True),
        ({**good, "WIRE_RAW_KEY_SENTINEL": True}, False),
        ({**good, "cacheScope": "WIRE_RAW_VALUE_SENTINEL"}, False),
    ):
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps({"jsonrpc": "2.0", "id": 1, "result": value}).encode() + b"\n")
        writer = Writer()
        wire = _ProtocolConnection(SimpleNamespace(stdin=writer, stdout=reader, pid=1), modern=True)
        if accepted:
            assert await wire.catalog("server/discover") == good
        else:
            with pytest.raises(AssertionError):
                await wire.catalog("server/discover")
            assert "shape" not in wire.frames[0]
        assert [request["method"] for request in writer.messages] == ["server/discover"]
        assert wire.frames[0]["received"] == 1
