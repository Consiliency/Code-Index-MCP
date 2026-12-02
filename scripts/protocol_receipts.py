#!/usr/bin/env python3
"""Private, fail-closed input and receipt checks for the WIRE phase."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

PHASE = "WIRE"
JULY = "2026-07-28"
LEGACY = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
CATALOG = (
    "symbol_lookup",
    "search_code",
    "get_status",
    "list_plugins",
    "reindex",
    "write_summaries",
    "summarize_sample",
    "handshake",
)
CAPS = {"workers": 2, "memory_bytes": 512 * 1024 * 1024}
PACKAGED = (
    "july_discover",
    "july_symbol",
    "july_lexical_hit",
    "july_ready_miss",
    "july_sibling_refusal",
    "july_offer_retry",
    "july_first_call",
    "november_fresh",
    "july_catalog_transitions",
    "july_sync_mutations",
    "july_stream_discipline",
)
TESTS = {
    "development_wire": {
        "discover_missing_caps": "tests/test_mcp2_stdio_wire.py::test_discover_missing_caps",
        "discover_missing_version": "tests/test_mcp2_stdio_wire.py::test_discover_missing_version",
        "modern_call_missing_metadata": "tests/test_mcp2_stdio_wire.py::test_modern_call_missing_metadata",
        "legacy_unknown_offer": "tests/test_mcp2_stdio_wire.py::test_legacy_unknown_offer",
        "malformed_recovery": "tests/test_mcp2_stdio_wire.py::test_malformed_stdio_lines_get_json_rpc_errors_and_valid_lines_pass",
        "middleware_startup_guard": "tests/test_mcp2_stdio_wire.py::test_startup_refuses_an_mcp_without_the_middleware_contract",
        **{
            f"legacy_{era}": f"tests/test_mcp2_stdio_wire.py::test_legacy_inventory[{era}]"
            for era in LEGACY
        },
        "development_child_identity": "tests/smoke/test_mcpeval_sdk_surface.py::test_official_sdk_proves_mcpeval_metadata_structured_fail_closed_and_task_surfaces",
    },
    "synthetic_peer": {
        f"{case}": f"tests/test_mcp2_stdio_wire.py::test_client_discovery_selection[{case}]"
        for case in ("fallback_legacy_reply", "fallback_timeout", "retry_version_error")
    },
    "checker_control": {
        "receipt_controls": "tests/test_mcp_protocol_receipts.py::test_wire_receipt_controls",
    },
    "documentation": {
        "dated_wire_claims": "tests/docs/test_mcpbase_baseline_audit.py::test_v8_history_and_wire_evidence_scope",
    },
}
SCENARIOS = {"packaged_stdio": PACKAGED, **{kind: tuple(cases) for kind, cases in TESTS.items()}}


class ReceiptError(ValueError):
    """A sanitized validation failure."""


def require(condition: Any, reason: str) -> None:
    if not condition:
        raise ReceiptError(reason)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def private(path: Path, *, directory: bool = False) -> Path:
    require(path.is_absolute() and ".." not in path.parts, "unsafe_path")
    require(path.resolve() == path, "unsafe_path")
    info = path.stat()
    kind, mode = (stat.S_ISDIR, 0o700) if directory else (stat.S_ISREG, 0o600)
    require(kind(info.st_mode) and stat.S_IMODE(info.st_mode) == mode, "unsafe_mode")
    require(
        info.st_uid == os.getuid() and (directory or info.st_nlink == 1), "unsafe_owner_or_link"
    )
    return path


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        require(key not in result, "duplicate_key")
        result[key] = value
    return result


def load(path: Path) -> Any:
    private(path)
    require(path.stat().st_size <= 4 * 1024 * 1024, "receipt_size")
    return json.loads(
        path.read_bytes(),
        object_pairs_hook=_unique_keys,
        parse_constant=lambda _: require(False, "nonfinite_value"),
    )


def publish(path: Path, payload: Any) -> None:
    """Publish complete JSON atomically without overwriting any destination."""
    private(path.parent, directory=True)
    require(not path.exists() and not path.is_symlink(), "stale_destination")
    fd, temporary = tempfile.mkstemp(prefix=".writing-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(payload, stream, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
    finally:
        os.unlink(temporary)


def git_revision(root: Path) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True
    ).strip()


def keys(value: Any, expected: set[str], reason: str = "unexpected_keys") -> None:
    require(type(value) is dict and value.keys() == expected, reason)


def is_digest(value: Any, length: int = 64) -> bool:
    return type(value) is str and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def preflight(manifest_path: Path, root: Path) -> dict[str, Any]:
    private(root, directory=True)
    require(manifest_path.parent == root, "manifest_location")
    manifest = load(manifest_path)
    keys(
        manifest,
        {
            "schema",
            "phase",
            "nonce",
            "owner",
            "authority",
            "verifier_revision",
            "source_revision",
            "lock_sha256",
            "fixture_sha256",
            "config_sha256",
            "wheel",
            "wheel_sha256",
            "install_root",
            "caps",
            "scenarios",
            "verifier_python",
        },
    )
    require(
        manifest["schema"] == "mcp_protocol_run.v1" and manifest["phase"] == PHASE,
        "manifest_schema",
    )
    require(is_digest(manifest["nonce"], 32), "manifest_nonce")
    require(
        manifest["owner"] == os.getuid() and manifest["authority"] == "disposable_local_fixture",
        "manifest_authority",
    )
    for key in ("lock_sha256", "fixture_sha256", "config_sha256", "wheel_sha256"):
        require(is_digest(manifest[key]), "manifest_digest")
    require(is_digest(manifest["source_revision"], 40), "source_revision")
    require(
        manifest["verifier_revision"] == git_revision(Path(__file__).resolve().parents[1]),
        "verifier_revision",
    )
    require(manifest["caps"] == CAPS, "manifest_caps")
    require(
        manifest["scenarios"] == {kind: list(ids) for kind, ids in SCENARIOS.items()},
        "manifest_scenarios",
    )
    for name, value in {
        "MCP_PROTOCOL_EVIDENCE_ROOT": str(root),
        "MCP_PROTOCOL_RUN_MANIFEST": str(manifest_path),
        "MCP_PROTOCOL_WHEEL": manifest["wheel"],
        "MCP_PROTOCOL_WHEEL_SHA256": manifest["wheel_sha256"],
        "MCP_PROTOCOL_INSTALL_ROOT": manifest["install_root"],
        "MCP_PROTOCOL_VERIFIER_PYTHON": manifest["verifier_python"],
    }.items():
        require(os.environ.get(name) == value, "manifest_environment")
    require(manifest["verifier_python"] == sys.executable, "verifier_python")
    install = private(Path(manifest["install_root"]), directory=True)
    wheel = Path(manifest["wheel"])
    require(wheel.parent == install / "wheel", "wheel_location")
    require(wheel.exists(), "missing_wheel")
    require(digest(private(wheel)) == manifest["wheel_sha256"], "wheel_digest")
    record = load(install / "install.json")
    for key in ("source_revision", "lock_sha256", "wheel_sha256"):
        require(record[key] == manifest[key], "install_binding")
    require(record["wheel"] == str(wheel), "install_binding")
    require(record["entrypoint"] == str(install / "venv/bin/index-it-mcp"), "install_executable")
    require(Path(record["entrypoint"]).is_file(), "install_executable")
    require(record["dependencies"] == verify_install_files(install, record), "install_dependencies")
    return manifest


def verify_install_files(install: Path, record: dict[str, Any]) -> dict[str, str]:
    python = install / "venv/bin/python"
    require(record["python"] == str(python), "install_python")
    command = (
        "import importlib.metadata as m,json,sys,sysconfig;"
        "print(json.dumps([sys.prefix,sysconfig.get_path('purelib'),"
        "{d.metadata['Name'].lower():d.version for d in m.distributions()}]))"
    )
    prefix, site, dependencies = json.loads(
        subprocess.check_output(
            [str(python), "-I", "-c", command],
            cwd=install,
            env={"PATH": os.defpath},
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
    )
    require(Path(prefix).resolve() == install / "venv", "install_prefix")
    site = Path(site)
    require(site.resolve().is_relative_to(install / "venv"), "install_origin")
    with zipfile.ZipFile(record["wheel"]) as wheel:
        records = [name for name in wheel.namelist() if name.endswith(".dist-info/RECORD")]
        require(len(records) == 1, "wheel_record")
        for name, expected, size in csv.reader(io.StringIO(wheel.read(records[0]).decode())):
            if name == records[0]:
                continue
            target = site / name
            require(target.resolve().is_relative_to(site), "install_record_path")
            require(type(expected) is str and expected.startswith("sha256="), "install_record_hash")
            actual = base64.urlsafe_b64encode(bytes.fromhex(digest(target))).decode().rstrip("=")
            require(
                expected == "sha256=" + actual and target.stat().st_size == int(size),
                "install_file_digest",
            )
    require(dependencies.get("mcp") == dependencies.get("mcp-types") == "2.3.0", "install_sdk")
    return dependencies


def binding(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        key: manifest[key]
        for key in (
            "phase",
            "nonce",
            "owner",
            "verifier_revision",
            "source_revision",
            "lock_sha256",
            "fixture_sha256",
            "config_sha256",
            "wheel_sha256",
        )
    }


METHODS = {"server/discover", "initialize", "notifications/initialized", "tools/list", "tools/call"}
WIRE_CASES = {
    "july_discover": ("retry", [(2, "rpc_result")]),
    "july_symbol": ("queries", [(1, "tool_result")]),
    "july_lexical_hit": ("queries", [(2, "tool_result")]),
    "july_ready_miss": ("queries", [(3, "tool_result")]),
    "july_sibling_refusal": ("queries", [(4, "tool_result")]),
    "july_offer_retry": ("retry", [(1, "rpc_error"), (2, "rpc_result")]),
    "july_first_call": ("first_call", [(1, "tool_result")]),
    "november_fresh": ("november", [(1, "rpc_result"), (3, "rpc_result"), (4, "tool_result")]),
    "july_catalog_transitions": (
        "transitions",
        [(i, "rpc_result" if i in {1, 2, 8, 9, 11, 12} else "tool_result") for i in range(1, 14)],
    ),
    "july_sync_mutations": ("mutations", [(i, "tool_result") for i in range(1, 5)]),
    "july_stream_discipline": ("fresh_auth", [(1, "tool_result")]),
}
SESSION_METHODS = {
    "retry": ["server/discover"] * 2,
    "queries": ["tools/call"] * 4,
    "first_call": ["tools/call"],
    "november": ["initialize", "notifications/initialized", "tools/list", "tools/call"],
    "transitions": (
        ["server/discover", "tools/list"]
        + ["tools/call"] * 5
        + ["server/discover", "tools/list", "tools/call"]
        + ["server/discover", "tools/list", "tools/call"]
    ),
    "mutations": ["tools/call"] * 4,
    "fresh_auth": ["tools/call"],
}
TOOL_OUTCOMES = {
    "queries": ["hit", "hit", "ready_miss", "index_unavailable"],
    "first_call": ["hit"],
    "november": ["hit"],
    "transitions": [
        "handshake_required",
        "handshake_required",
        "handshake_required",
        "success",
        "index_unavailable",
        "success",
        "hit",
    ],
    "mutations": ["success", "hit", "success", "hit"],
    "fresh_auth": ["handshake_required"],
    "retry": [],
}


def verify_wire(root: Path, manifest: dict[str, Any]) -> None:
    path = root / "wire.json"
    require(path.exists(), "missing_wire")
    wire = load(path)
    keys(
        wire,
        {
            "schema",
            "binding",
            "started_ns",
            "elapsed_ns",
            "probe",
            "sessions",
            "cases",
            "witnesses",
        },
    )
    require(wire["schema"] == "mcp_protocol_wire.v1", "wire_schema")
    require(wire["binding"] == binding(manifest), "wire_binding")
    for field in ("started_ns", "elapsed_ns"):
        require(type(wire[field]) is int and wire[field] > 0, "wire_timestamp")
    _verify_identity(wire["probe"])
    require(
        wire["witnesses"]
        == {
            "sibling_common_dir": True,
            "default_ready_after_sibling": True,
            "transition_states": ["missing_index", "missing_index", "ready"],
            "mutation_equivalent": True,
            "wrong_interpreter": "identity_prefix",
            "missing_cap": "identity_caps",
        },
        "wire_witnesses",
    )
    keys(wire["sessions"], set(SESSION_METHODS))
    pids = {wire["probe"]["pid"]}
    for name, methods in SESSION_METHODS.items():
        session = wire["sessions"][name]
        keys(session, {"identity", "frames", "stderr_lines", "exit_code"})
        _verify_identity(session["identity"])
        pid = session["identity"]["pid"]
        require(pid not in pids, "boot_identity")
        pids.add(pid)
        require(type(session["exit_code"]) is int and session["exit_code"] == 0, "child_exit")
        require(
            type(session["stderr_lines"]) is int and session["stderr_lines"] > 0,
            "stream_diagnostics",
        )
        frames = session["frames"]
        require(type(frames) is list and len(frames) == len(methods), f"{name}_frame_count")
        outcomes = []
        for index, (method, frame) in enumerate(zip(methods, frames, strict=True), 1):
            _verify_frame(frame, method, index, name)
            if frame["envelope"] == "tool_result":
                outcomes.append(frame["outcome"])
        require(outcomes == TOOL_OUTCOMES[name], f"{name}_outcomes")
    require(type(wire["cases"]) is list and len(wire["cases"]) == len(PACKAGED), "wire_cases")
    for name, case in zip(PACKAGED, wire["cases"], strict=True):
        label, frames = WIRE_CASES[name]
        require(
            case
            == {
                "case_id": name,
                "evidence_kind": "packaged_stdio",
                "protocol": "2025-11-25" if label == "november" else JULY,
                "session": label,
                "frames": [number for number, _ in frames],
            },
            "wire_case_binding",
        )
        for number, envelope in frames:
            require(
                wire["sessions"][label]["frames"][number - 1]["envelope"] == envelope,
                "wire_case_envelope",
            )


def _verify_identity(value: Any) -> None:
    keys(value, {"origin", "python", "versions", "workers", "memory_bytes", "rss_bytes", "pid"})
    require(value["origin"] == "retained_venv", "identity_origin")
    python = value["python"]
    require(
        type(python) is list
        and len(python) == 3
        and all(type(n) is int for n in python)
        and python[:2] >= [3, 14],
        "identity_python",
    )
    keys(value["versions"], {"index-it-mcp", "mcp", "mcp-types"})
    require(value["versions"]["mcp"] == value["versions"]["mcp-types"] == "2.3.0", "identity_sdk")
    require(
        re.fullmatch(r"\d+\.\d+\.\d+", value["versions"]["index-it-mcp"]) is not None,
        "identity_package",
    )
    require(
        all(type(value[key]) is int and value[key] == cap for key, cap in CAPS.items()),
        "identity_caps",
    )
    require(
        all(type(value[key]) is int and value[key] > 0 for key in ("pid", "rss_bytes")),
        "identity_metrics",
    )


def _verify_frame(frame: Any, method: str, index: int, session: str) -> None:
    keys(
        frame,
        {"method", "sent", "received", "envelope", "outcome", "shape", "elapsed_ns", "sha256"},
    )
    require(
        method in METHODS and frame["method"] == method and frame["sent"] == index, "frame_sequence"
    )
    require(type(frame["elapsed_ns"]) is int and frame["elapsed_ns"] >= 0, "frame_timestamp")
    require(is_digest(frame["sha256"]), "frame_digest")
    shape = frame["shape"]
    if method == "notifications/initialized":
        require(
            frame["received"] is None
            and frame["envelope"] == "notification"
            and shape == {}
            and frame["outcome"] == "sent",
            "notification_shape",
        )
        return
    require(type(frame["received"]) is int and frame["received"] == index, "frame_correlation")
    if session == "retry" and index == 1:
        require(
            frame["envelope"] == "rpc_error"
            and frame["outcome"] == "unsupported_version"
            and shape == {"code": -32022, "request_matches": True, "supports_july": True},
            "retry_error",
        )
    elif method == "tools/call":
        require(frame["envelope"] == "tool_result", "tool_envelope")
        values = {
            "isError": frame["outcome"] in {"handshake_required", "index_unavailable"},
            "text": "json",
            "structured": True,
        }
        require(shape == values, "tool_shape")
    else:
        require(
            frame["envelope"] == "rpc_result" and frame["outcome"] == "success", "result_envelope"
        )
        modern = session != "november"
        expected = {"identity_matches": True}
        if modern:
            expected.update({"resultType": "complete", "ttlMs": 0, "cacheScope": "private"})
        if method == "server/discover":
            expected.update({"versions": [JULY], "capabilities": {"tools": {"listChanged": False}}})
        elif method == "tools/list":
            expected["tools"] = list(CATALOG)
        elif method == "initialize":
            expected["negotiated"] = "2025-11-25"
        require(shape == expected, "catalog_shape")


def verify_pytest(root: Path, manifest: dict[str, Any]) -> None:
    seen: set[str] = set()
    for path in sorted(root.glob("pytest-*.json")):
        report = load(path)
        keys(report, {"schema", "binding", "cases"})
        require(report["schema"] == "mcp_protocol_pytest.v1", "pytest_schema")
        require(report["binding"] == binding(manifest), "pytest_binding")
        require(type(report["cases"]) is list and report["cases"], "pytest_empty")
        for case in report["cases"]:
            keys(case, {"case_id", "evidence_kind", "nodeid", "selected", "outcome", "polarity"})
            kind, case_id = case["evidence_kind"], case["case_id"]
            require(TESTS.get(kind, {}).get(case_id) == case["nodeid"], "pytest_nodeid")
            require(case_id not in seen, "duplicate_case")
            require(case["selected"] is True and case["outcome"] == "passed", "pytest_outcome")
            require(
                case["polarity"]
                == ("negative_control" if kind == "checker_control" else "positive"),
                "pytest_polarity",
            )
            seen.add(case_id)
    require(seen == {case for cases in TESTS.values() for case in cases}, "pytest_missing_cases")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "verify"))
    parser.add_argument("--phase", choices=(PHASE,), required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        manifest = preflight(args.manifest, args.root)
        if args.command == "verify":
            verify_wire(args.root, manifest)
            verify_pytest(args.root, manifest)
    except ReceiptError as exc:
        print(f"WIRE receipt rejected ({exc})", file=sys.stderr)
        return 1
    except OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError:
        print("WIRE receipt rejected (unreadable_or_malformed)", file=sys.stderr)
        return 1
    print(f"WIRE {args.command} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
