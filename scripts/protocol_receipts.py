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
    private(wheel.parent, directory=True)
    require(wheel.exists(), "missing_wheel")
    require(digest(private(wheel)) == manifest["wheel_sha256"], "wheel_digest")
    record = load(install / "install.json")
    keys(
        record,
        {
            "source_revision",
            "lock_sha256",
            "wheel_sha256",
            "wheel",
            "entrypoint",
            "entrypoint_sha256",
            "constraints_sha256",
            "python",
            "dependencies",
        },
        "install_record",
    )
    for key in ("source_revision", "lock_sha256", "wheel_sha256"):
        require(record[key] == manifest[key], "install_binding")
    require(record["wheel"] == str(wheel), "install_binding")
    require(record["entrypoint"] == str(install / "venv/bin/index-it-mcp"), "install_executable")
    entrypoint = Path(record["entrypoint"])
    require(
        entrypoint.is_file()
        and entrypoint.resolve() == entrypoint
        and os.access(entrypoint, os.X_OK),
        "install_executable",
    )
    require(digest(entrypoint) == record["entrypoint_sha256"], "install_entrypoint_digest")
    require(
        digest(private(install / "constraints.txt")) == record["constraints_sha256"],
        "install_constraints_digest",
    )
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


def projection_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def outcome_id(phase: str, operation: str, mode: str, outcome: str) -> str:
    """Form the shared identifier for a normalized operation outcome."""
    return f"{phase}.{operation}.{mode}.{outcome}"


LEGACY_METHODS = (
    "initialize",
    "tools/list",
    "tools/call",
    "tools/call",
    "tasks/get",
    "tasks/list",
    "tasks/cancel",
    "tasks/result",
)
LEGACY_TASK_KEYS = {"taskId", "status", "createdAt", "lastUpdatedAt", "ttl", "pollInterval"}
LEGACY_TOOL_KEYS = {"name", "title", "description", "inputSchema", "outputSchema", "annotations"}
LEGACY_CALL_KEYS = {"content", "isError", "structuredContent"}
LEGACY_TEXT = {"value": None}


def legacy_frame_schema(sequence: int) -> dict[str, set[str]]:
    """Return fixed object keys for each serialized inventory fixture."""
    fields = {"outer": {"jsonrpc", "id", "result"}}
    if sequence == 1:
        fields.update(
            {
                "result": {"protocolVersion", "capabilities", "serverInfo", "instructions"},
                "result.capabilities": {"experimental", "tools", "tasks"},
                "result.capabilities.experimental": set(),
                "result.capabilities.tools": {"listChanged"},
                "result.capabilities.tasks": {"list", "cancel", "requests"},
                "result.capabilities.tasks.list": set(),
                "result.capabilities.tasks.cancel": set(),
                "result.capabilities.tasks.requests": {"tools"},
                "result.capabilities.tasks.requests.tools": {"call"},
                "result.capabilities.tasks.requests.tools.call": set(),
                "result.serverInfo": {"name", "version"},
            }
        )
    elif sequence == 2:
        fields["result"] = {"tools"}
        for index, name in enumerate(CATALOG):
            path = f"result.tools.{index}"
            fields[path] = LEGACY_TOOL_KEYS
            if name in {"reindex", "write_summaries"}:
                fields[path] = LEGACY_TOOL_KEYS | {"execution"}
                fields[path + ".execution"] = {"taskSupport"}
    elif sequence in {3, 8}:
        fields.update(
            {
                "result": LEGACY_CALL_KEYS,
                "result.content.0": {"type", "text"},
                "result.structuredContent": {"value"},
            }
        )
        if sequence == 8:
            fields["result"] = LEGACY_CALL_KEYS | {"_meta"}
            fields["result._meta"] = {"io.modelcontextprotocol/related-task"}
            fields["result._meta.related_task"] = {"taskId"}
    elif sequence == 4:
        fields["result"] = {"task"}
        fields["result.task"] = LEGACY_TASK_KEYS
    elif sequence == 5:
        fields["result"] = LEGACY_TASK_KEYS
    elif sequence == 6:
        fields["result"] = {"tasks"}
        fields["result.tasks.0"] = LEGACY_TASK_KEYS
    elif sequence == 7:
        fields["result"] = LEGACY_TASK_KEYS | {"statusMessage"}
    return fields


def verify_legacy_inventory(value: Any, era: str) -> None:
    keys(value, {"offered", "negotiated", "frames"}, "legacy_keys")
    require(value["offered"] == value["negotiated"] == era, "legacy_revision")
    require(
        type(value["frames"]) is list and len(value["frames"]) == len(LEGACY_METHODS),
        "legacy_frame_count",
    )
    for sequence, (method, frame) in enumerate(
        zip(LEGACY_METHODS, value["frames"], strict=True), 1
    ):
        keys(
            frame,
            {"method", "sent", "received", "envelope", "objects", "text_sha256"},
            "legacy_frame_keys",
        )
        require(
            frame["method"] == method
            and type(frame["sent"]) is int
            and type(frame["received"]) is int
            and frame["sent"] == frame["received"] == sequence,
            "legacy_correlation",
        )
        expected = {
            path: {
                "keys": sorted(members),
                "null": ["value"] if path == "result.structuredContent" else [],
            }
            for path, members in legacy_frame_schema(sequence).items()
        }
        require(frame["objects"] == expected, "legacy_inventory")
        require(
            frame["envelope"] == ("tool_result" if sequence in {3, 8} else "rpc_result"),
            "legacy_envelope",
        )
        require(
            frame["text_sha256"]
            == (projection_digest(LEGACY_TEXT) if sequence in {3, 8} else None),
            "legacy_text",
        )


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


TOOL_OPERATIONS = {
    "queries": ["symbol_lookup", "search_code", "search_code", "search_code"],
    "first_call": ["search_code"],
    "november": ["search_code"],
    "transitions": [
        "search_code",
        "handshake",
        "search_code",
        "handshake",
        "search_code",
        "reindex",
        "search_code",
    ],
    "mutations": ["reindex", "search_code", "reindex", "search_code"],
    "fresh_auth": ["search_code"],
    "retry": [],
}
EVIDENCE_KINDS = frozenset(
    (*SCENARIOS, "injected_handler", "independent_storage", "named_client", "pmcp_consumer")
)
MODES = frozenset({"sync", "task", "task_result"})
TOOL_RESULT_OUTCOMES = frozenset(
    {
        "hit",
        "ready_miss",
        "not_found",
        "served_stale",
        "degraded",
        "index_unavailable",
        "semantic_not_ready",
        "semantic_search_failed",
        "invalid_input",
        "handshake_required",
        "initialization_error",
        "dispatch_error",
        "unknown_name",
        "unknown_method",
        "capacity",
    }
)
MUTATION_OUTCOMES = frozenset(
    {
        "success",
        "zero_work",
        "partial_commit",
        "scope_refusal",
        "backend_unavailable",
        "writer_busy",
        "rebuild_in_progress",
        "worker_error",
        "cancelled",
    }
)
TASK_OUTCOMES = frozenset(
    {
        "cancel_accepted",
        "cancel_late",
        "cancel_repeat",
        "draining",
        "poll_after_settlement",
        "waiter_retrieval",
        "expired",
        "readmitted",
        "checkpoint_owner",
        "forbidden_mode",
        "handshake_required",
        "invalid_id",
        "invalid_cursor",
        "safe_error",
    }
)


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
        keys(
            session,
            {
                "identity",
                "frames",
                "stderr_lines",
                "exit_code",
                "reported_evictions",
                "backend_peak_rss",
                "worker_tree_peak_rss",
                "stderr_control_seen",
            },
        )
        _verify_identity(session["identity"])
        require(
            all(
                type(session[key]) is int and session[key] >= 0
                for key in ("reported_evictions", "backend_peak_rss", "worker_tree_peak_rss")
            )
            and session["backend_peak_rss"] >= session["identity"]["rss_bytes"],
            "stream_metrics",
        )
        pid = session["identity"]["pid"]
        require(pid not in pids, "boot_identity")
        pids.add(pid)
        require(type(session["exit_code"]) is int and session["exit_code"] == 0, "child_exit")
        require(
            type(session["stderr_lines"]) is int and session["stderr_lines"] > 0,
            "stream_diagnostics",
        )
        require(session["stderr_control_seen"] is (name == "first_call"), "stderr_control")
        frames = session["frames"]
        require(type(frames) is list and len(frames) == len(methods), f"{name}_frame_count")
        tools = []
        for index, (method, frame) in enumerate(zip(methods, frames, strict=True), 1):
            _verify_frame(frame, method, index, name, pid)
            require(
                frame["outcome_id"]
                == outcome_id(PHASE, frame["operation"], "sync", frame["outcome"]),
                "frame_outcome_id",
            )
            if frame["envelope"] == "tool_result":
                tools.append((frame["operation"], frame["outcome"]))
        require(
            tools == list(zip(TOOL_OPERATIONS[name], TOOL_OUTCOMES[name], strict=True)),
            f"{name}_outcomes",
        )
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
    _verify_versions(value)
    require(
        all(type(value[key]) is int and value[key] > 0 for key in ("pid", "rss_bytes")),
        "identity_metrics",
    )


def _verify_versions(value: Any) -> None:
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


def _verify_frame(frame: Any, method: str, index: int, session: str, pid: int) -> None:
    keys(
        frame,
        {
            "method",
            "operation",
            "mode",
            "variant",
            "sent",
            "received",
            "envelope",
            "outcome",
            "shape",
            "elapsed_ns",
            "sha256",
            "commit_count",
            "pid",
            "outcome_id",
        },
    )
    require(
        method in METHODS
        and frame["method"] == method
        and type(frame["sent"]) is int
        and frame["sent"] == index,
        "frame_sequence",
    )
    require(frame["mode"] == "sync", "frame_mode")
    require(type(frame["pid"]) is int and frame["pid"] == pid, "frame_boot_identity")
    require(
        frame["variant"]
        == ("obsolete_task" if (session, index) == ("mutations", 3) else "ordinary"),
        "frame_variant",
    )
    expected_commits = int(
        (session, index) in {("transitions", 10), ("mutations", 1), ("mutations", 3)}
    )
    require(
        type(frame["commit_count"]) is int and frame["commit_count"] == expected_commits,
        "frame_commits",
    )
    if method != "tools/call":
        require(frame["operation"] == method, "frame_operation")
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
        require(frame["sha256"] == projection_digest(shape), "frame_digest")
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
        require(projection_digest(shape) == projection_digest(expected), "catalog_shape")
    require(frame["sha256"] == projection_digest(shape), "frame_digest")


def verify_pytest(root: Path, manifest: dict[str, Any]) -> None:
    seen: set[str] = set()
    for path in sorted(root.glob("pytest-*.json")):
        report = load(path)
        keys(report, {"schema", "binding", "cases"})
        require(report["schema"] == "mcp_protocol_pytest.v1", "pytest_schema")
        require(report["binding"] == binding(manifest), "pytest_binding")
        require(type(report["cases"]) is list and report["cases"], "pytest_empty")
        for case in report["cases"]:
            keys(
                case,
                {
                    "case_id",
                    "evidence_kind",
                    "nodeid",
                    "selected",
                    "outcome",
                    "polarity",
                    "observation",
                },
            )
            kind, case_id = case["evidence_kind"], case["case_id"]
            require(TESTS.get(kind, {}).get(case_id) == case["nodeid"], "pytest_nodeid")
            require(case_id not in seen, "duplicate_case")
            require(case["selected"] is True and case["outcome"] == "passed", "pytest_outcome")
            require(
                case["polarity"]
                == ("negative_control" if kind == "checker_control" else "positive"),
                "pytest_polarity",
            )
            verify_test_observation(case_id, case["observation"])
            seen.add(case_id)
    require(seen == {case for cases in TESTS.values() for case in cases}, "pytest_missing_cases")


def verify_test_observation(case: str, observation: Any) -> None:
    era = case.removeprefix("legacy_")
    if era in LEGACY:
        verify_legacy_inventory(observation, era)
    elif case == "development_child_identity":
        keys(
            observation,
            {"origin", "python", "versions", "workers", "memory_bytes"},
            "development_identity_keys",
        )
        require(observation["origin"] == "development_checkout", "development_origin")
        _verify_versions(observation)
    elif case in {"fallback_legacy_reply", "fallback_timeout", "retry_version_error"}:
        if case == "retry_version_error":
            expected = {
                "methods": ["server/discover", "server/discover"],
                "offers": ["2099-01-01", JULY],
            }
        else:
            expected = {
                "methods": ["server/discover", "initialize", "notifications/initialized"],
                "offers": [JULY],
            }
        require(observation == expected, "synthetic_transcript")
    else:
        require(observation is None, "pytest_observation")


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
