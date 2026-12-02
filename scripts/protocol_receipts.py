#!/usr/bin/env python3
"""Private, fail-closed input and receipt checks for the WIRE phase."""

from __future__ import annotations

import argparse
import base64
import csv
from email.parser import BytesParser
import hashlib
import io
from importlib.machinery import PathFinder
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import tomllib
import zipfile
from dataclasses import dataclass, replace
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
MEASURE_CASES = {
    f"tests/test_mcp_sync_cancellation.py::test_{scope}_reindex_cancellation[{timing}-{arm}]":
    (scope, timing, arm)
    for scope, timings in {
        "scoped": ("first_transaction", "committed_stage"),
        "staged": ("first_transaction", "before_publish", "after_publish"),
    }.items()
    for timing in timings
    for arm in ("cancel", "control")
}
MEASURE_CASES.update({
    f"tests/test_mcp_sync_cancellation.py::test_summary_batch_cancellation[{timing}-{arm}]":
    ("summary", timing, arm)
    for timing in ("provider_pending", "provider_returned")
    for arm in ("cancel", "control")
})
MEASURE_CASES["tests/test_mcp_sync_cancellation.py::test_july_cancel_session"] = (
    "packaged", "reachability", "control",
)
MEASURE_SELECTORS = {
    "measure-storage": ("tests/test_mcp_sync_cancellation.py",),
    "measure-controls": ("tests/test_mcp_protocol_receipts.py", "tests/test_mcp_client_progress_collector.py"),
    "measure-docs": (
        "tests/docs/test_mcp_measure_note.py",
        "tests/docs/test_mcpeval_surface_matrix.py",
        "tests/docs/test_mcpeval_evidence_contract.py",
    ),
}
MEASURE_CONTROL_GROUPS = {
    "measure-controls": {
        "tests/test_mcp_protocol_receipts.py": {
            "test_measure_summary_controls": (
                "activity",
                "responses",
                "fence",
                "prior_batch",
                "atomicity",
                "empty_batch",
                "attribution",
                "readers",
            ),
            "test_wire_receipt_controls": (),
            "test_measure_integrated_custody": (),
            "test_measure_control_inventory": (),
            "test_measure_native_original": (),
        },
        "tests/test_mcp_client_progress_collector.py": {
            "test_version_probe_excludes_unexpected_output": (
                "wrong_shape",
                "wrong_client",
                "extra_text",
                "empty",
            ),
            "test_version_probe_accepts_named_client": (),
            "test_lifetime_and_backpressure": (),
            "test_handler_closes_lifetime_on_success_and_error": (),
            "test_suppressed_keeps_wire_quiet": (),
            "test_wire_requires_correlated_july_discovery_before_status": (),
            "test_wire_projects_sensitive_results": (),
            "test_mechanics_comparison_requires_matched_independent_evidence": (),
            "test_tokenless_completed_and_timeout_are_different": (),
            "test_native_authorization_defaults_closed": (),
            "test_legacy_feasibility_stops_before_any_mutation": (),
            "test_collection_probes_over_deadline_completion": (),
            "test_collection_records_malformed_observer": (),
            "test_offline_collection_skips_version_probe": (),
            "test_collection_mode_across_processes": (),
            "test_native_observer_rejects_raw_output": (),
            "test_emitting_real_writer_silences_cancelled_request": (),
            "test_installed_adapter_mechanics": ("suppressed", "emitting"),
        },
    },
    "measure-docs": {
        "tests/docs/test_mcp_measure_note.py": {
            "test_measure_note_requires_ready_scoped_baseline": (),
            "test_measure_note_rejects_edited_claims": (
                "adopt",
                "decline",
                "missing_owner",
                "swapped_markers",
                "extra_claim",
            ),
        },
        "tests/docs/test_mcpeval_surface_matrix.py": {
            "test_evaluation_matrix_names_current_client_and_transport_surfaces": (),
            "test_public_docs_keep_stdio_primary_and_fastapi_non_mcp": (),
        },
        "tests/docs/test_mcpeval_evidence_contract.py": {
            "test_mcpeval_evaluation_doc_has_required_sections": (),
            "test_mcpeval_evaluation_doc_points_to_phase_owned_evidence": (),
        },
    },
}


def measure_control_nodes(invocation: str) -> set[str]:
    return {
        f"{file}::{test}{suffix}"
        for file, tests in MEASURE_CONTROL_GROUPS[invocation].items()
        for test, ids in tests.items()
        for suffix in ([f"[{case}]" for case in ids] or [""])
    }


ACCEPTED_WIRE_SHA256 = "88f86014ee78a7df5439f7780a2a4482429d1fbce0f793b5cc84856b64540fa2"
MEASURE_FILES = {
    "plans/phase-plan-v14-MEASURE.md",
    "scripts/collect_mcp_client_progress.py",
    "scripts/mcp_client_measurement_server.py",
    "scripts/validate_mcp_measure_note.py",
    *(file for selectors in MEASURE_SELECTORS.values() for file in selectors),
}
VERIFIER_FILES = frozenset(
    {
        "scripts/check_mcp_protocol_phase.sh",
        "scripts/protocol_receipts.py",
        "scripts/release_smoke.py",
        "scripts/installed_runtime_smoke.py",
        "tests/mcp_protocol_case_report.py",
        "tests/conftest.py",
        "tests/__init__.py",
        "tests/fixtures/multi_repo.py",
        "tests/fixtures/__init__.py",
        "tests/test_release_metadata.py",
        "pytest.ini",
        "pyproject.toml",
        "plans/phase-plan-v14-WIRE.md",
        "docs/SUPPORT_MATRIX.md",
        "docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md",
        "docs/status/MCP_COMPATIBILITY_EVALUATION.md",
        "specs/phase-plans-v8.md",
        "specs/phase-plans-v14.md",
        *(node.split("::", 1)[0] for cases in TESTS.values() for node in cases.values()),
    }
)
PYTEST_INVOCATIONS = {
    "development": ("development_wire", "synthetic_peer"),
    "documentation": ("documentation",),
    "controls": ("checker_control",),
}
PYTEST_OPTIONS = (
    "-c",
    "pytest.ini",
    "--confcutdir=tests",
    "-o",
    "addopts=",
    "-o",
    "log_cli=false",
    "--no-cov",
    "--tb=no",
    "--show-capture=no",
    "-p",
    "no:xdist",
    "-p",
    "no:cacheprovider",
    "-p",
    "pytest_cov.plugin",
    "-p",
    "pytest_asyncio.plugin",
    "-p",
    "pytest_timeout",
    "-p",
    "tests.mcp_protocol_case_report",
    "-q",
)


def invocation_selectors(name: str) -> tuple[str, ...]:
    if name in MEASURE_SELECTORS:
        return MEASURE_SELECTORS[name]
    return tuple(
        dict.fromkeys(
            node.split("::", 1)[0]
            for kind in PYTEST_INVOCATIONS[name]
            for node in TESTS[kind].values()
        )
    )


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
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def git_revision(root: Path) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True
    ).strip()


def keys(value: Any, expected: set[str], reason: str = "unexpected_keys") -> None:
    require(type(value) is dict and value.keys() == expected, reason)


def is_digest(value: Any, length: int = 64) -> bool:
    return type(value) is str and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def verify_checkout(root: Path, revision: str, phase: str = PHASE) -> None:
    require(git_revision(root) == revision, "verifier_revision")
    for relative in ("pytest.py", "pytest", "scripts/__init__.py", "sitecustomize.py"):
        path = root / relative
        require(not path.exists() and not path.is_symlink(), "verifier_import_shadow")
    conftest_dirs = {root}
    tests = root / "tests"
    invocations = PYTEST_INVOCATIONS if phase == PHASE else MEASURE_SELECTORS
    for invocation in invocations:
        for selector in invocation_selectors(invocation):
            directory = (root / selector.split("::", 1)[0]).parent
            while directory != tests:
                conftest_dirs.add(directory)
                directory = directory.parent
    for directory in conftest_dirs:
        path = directory / "conftest.py"
        require(not path.exists() and not path.is_symlink(), "verifier_conftest")
    files = VERIFIER_FILES if phase == PHASE else VERIFIER_FILES | MEASURE_FILES
    if phase == "MEASURE":
        # The note is generated from originals after collection. The dedicated
        # verifier compares it byte-for-byte with their normalized projection.
        files = files - {"docs/status/MCP_COMPATIBILITY_EVALUATION.md"}
    status = subprocess.check_output(
        [
            "git",
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            "scripts",
            "tests",
            "mcp_server",
            "pyproject.toml",
            "uv.lock",
            *sorted(files),
        ],
        cwd=root,
        stderr=subprocess.DEVNULL,
    )
    require(not status, "verifier_checkout")
    for filename in sorted(files):
        path = root / filename
        source = subprocess.run(
            ["git", "cat-file", "blob", f"{revision}:{filename}"],
            cwd=root,
            capture_output=True,
            timeout=10,
        )
        require(
            source.returncode == 0
            and path.is_file()
            and path.resolve() == path
            and source.stdout == path.read_bytes(),
            "verifier_bytes",
        )


def verify_pytest_plugins(root: Path) -> None:
    """Check the explicit pytest imports without executing their loaders."""
    site = Path(sysconfig.get_path("purelib")).resolve()
    search = [str(root), *sys.path[1:]]
    for module in ("pytest", "_pytest", "pytest_cov", "pytest_asyncio", "pytest_timeout"):
        spec = PathFinder.find_spec(module, search)
        filename = f"{module}.py" if module == "pytest_timeout" else f"{module}/__init__.py"
        require(
            spec is not None and spec.origin is not None
            and Path(spec.origin).resolve() == site / filename,
            "pytest_module_origin",
        )
        if module in {"pytest_cov", "pytest_asyncio"}:
            plugin = PathFinder.find_spec(f"{module}.plugin", spec.submodule_search_locations)
            require(
                plugin is not None and plugin.origin is not None
                and Path(plugin.origin).resolve() == site / module / "plugin.py",
                "pytest_module_origin",
            )


def verify_external_root(root: Path, source: Path, verifier: Path) -> None:
    require(
        not any(
            root.resolve().is_relative_to(checkout.resolve()) for checkout in (source, verifier)
        ),
        "checkout_evidence_root",
    )


def verify_source(source: Path, manifest: dict[str, Any]) -> None:
    require(git_revision(source) == manifest["source_revision"], "source_revision")
    require(digest(source / "uv.lock") == manifest["lock_sha256"], "source_lock")


DIAGNOSTIC_MARKERS = (
    b"MEASURE_RAW_SENTINEL",
    b"WIRE_PYTEST_",
    b"WIRE_RAW_",
    b"WIRE_PRIVATE_DIAGNOSTIC_SENTINEL",
    b"WIRE_SDK_CHILD_DIAGNOSTIC_SENTINEL",
    b"WIRE_VALUE_SENTINEL",
    b"WIRE_KEY_SENTINEL",
    b"Traceback (most recent call last)",
)


def audit_outputs(
    root: Path, excluded: frozenset[Path] = frozenset(), private_paths: tuple[Path, ...] = ()
) -> None:
    """Scan persisted outputs, including nested files, without echoing their contents."""
    pending = [private(root, directory=True)]
    markers = DIAGNOSTIC_MARKERS + tuple(os.fsencode(path) for path in private_paths)
    while pending:
        directory = pending.pop()
        for path in directory.iterdir():
            if path in excluded:
                continue
            require(not path.is_symlink(), "diagnostic_output_link")
            if path.is_dir():
                pending.append(private(path, directory=True))
                continue
            content = private(path).read_bytes()
            require(not any(marker in content for marker in markers), "diagnostic_output")


def verify_environments(
    source: Path, verifier: Path, install: Path, record: dict[str, Any]
) -> None:
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from release_smoke import validate_wheel_source

    validate_wheel_source(Path(record["wheel"]), source)

    export = subprocess.check_output(
        ["uv", "export", "--locked", "--no-dev", "--no-emit-project", "--no-hashes"],
        cwd=source,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=30,
    )
    constraints = {}
    for line in export.splitlines():
        if not line or line.startswith(("#", " ")):
            continue
        requirement = Requirement(line)
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        (specifier,) = requirement.specifier
        require(specifier.operator == "==", "install_lock_pin")
        constraints[canonicalize_name(requirement.name)] = specifier.version
    installed = {
        canonicalize_name(name): version
        for name, version in record["dependencies"].items()
        if name != "index-it-mcp"
    }
    require(installed == constraints, "install_locked_inventory")
    checked = subprocess.run(
        ["uv", "sync", "--check", "--locked", "--extra", "dev", "--python", sys.executable],
        cwd=verifier,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": sys.prefix},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    require(checked.returncode == 0, "verifier_locked_environment")


def verify_measure_resources(
    *, membership: Path = Path("/proc/self/cgroup"), mount: Path = Path("/sys/fs/cgroup")
) -> None:
    """Check the Linux process-tree limits, including inherited limits."""
    unified = membership.read_text().splitlines()
    path = next((entry[3:] for entry in unified if entry.startswith("0::/")), None)
    require(path is not None, "measure_cgroup")
    group = mount / path.lstrip("/")
    memory_limits = []
    cpu_limits = []
    while True:
        # A namespace root can expose caps. The global hierarchy root may omit
        # either controller file, leaving descendant limits in effect.
        memory_file = group / "memory.max"
        if group != mount or memory_file.exists():
            memory = memory_file.read_text().strip()
            if memory != "max":
                memory_limits.append(int(memory))
        cpu_file = group / "cpu.max"
        if group != mount or cpu_file.exists():
            quota, period = cpu_file.read_text().split()
            if quota != "max":
                cpu_limits.append(int(quota) / int(period))
        if group == mount:
            break
        group = group.parent
    require(memory_limits and 0 < min(memory_limits) <= 4 * 1024**3, "measure_memory_limit")
    require(cpu_limits and 0 < min(cpu_limits) <= 2, "measure_cpu_limit")


def preflight(manifest_path: Path, root: Path, phase: str = PHASE) -> dict[str, Any]:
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
            "source_checkout",
            "platform",
            "lock_sha256",
            "fixture_sha256",
            "config_sha256",
            "wheel",
            "wheel_sha256",
            "install_root",
            "caps",
            "scenarios",
            "verifier_python",
        } | ({"measure"} if phase == "MEASURE" else set()),
    )
    require(
        manifest["schema"] == "mcp_protocol_run.v1" and manifest["phase"] == phase,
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
    verifier = Path(__file__).resolve().parents[1]
    source = Path(manifest["source_checkout"])
    require(source.is_absolute() and source.resolve() == source, "source_path")
    verify_external_root(root, source, verifier)
    verify_checkout(verifier, manifest["verifier_revision"], phase)
    verify_source(source, manifest)
    require(manifest["platform"] == [platform.system(), platform.machine()], "platform")
    require(manifest["caps"] == CAPS, "manifest_caps")
    require(
        manifest["scenarios"] == (
            {kind: list(ids) for kind, ids in SCENARIOS.items()} if phase == PHASE
            else {"measure_storage": list(MEASURE_CASES)}
        ),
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
    verify_pytest_plugins(verifier)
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
    verify_environments(source, verifier, install, record)
    if phase == "MEASURE":
        verify_measure_resources()
        require(
            manifest["fixture_sha256"] == digest(verifier / "tests/test_mcp_sync_cancellation.py")
            and manifest["config_sha256"] == digest(verifier / "scripts/check_mcp_protocol_phase.sh"),
            "measure_fixture_binding",
        )
        inputs = manifest["measure"]
        keys(inputs, {"accepted_wire", "client", "reference", "operation", "authority"})
        require(inputs["client"] == "Claude Code", "measure_client")
        require(inputs["reference"] == "Consiliency/Code-Index-MCP", "measure_reference")
        require(inputs["operation"] == "whole_repository_reindex", "measure_operation")
        require(inputs["authority"] == {"client_usd": 0, "indexer_usd": 0, "native_invocation": False},
                "measure_authority")
        accepted = private(Path(inputs["accepted_wire"]))
        require(digest(accepted) == ACCEPTED_WIRE_SHA256, "measure_wire_digest")
        wire = load(accepted)
        require(wire["schema"] == "mcp_protocol_wire.v1", "wire_schema")
        for field in ("source_revision", "lock_sha256", "wheel_sha256"):
            require(wire["binding"][field] == manifest[field], "measure_wire_binding")
        for entry in ("mcp_server", "pyproject.toml", "uv.lock"):
            object_ids = [
                subprocess.check_output(
                    ["git", "rev-parse", f"HEAD:{entry}"], cwd=checkout,
                    stderr=subprocess.DEVNULL, timeout=10,
                )
                for checkout in (source, verifier)
            ]
            require(object_ids[0] == object_ids[1], "measure_runtime_drift")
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
    require(
        dependencies.get("index-it-mcp") == wheel_version(Path(record["wheel"])), "install_package"
    )
    return dependencies


def wheel_version(path: Path) -> str:
    with zipfile.ZipFile(path) as wheel:
        metadata = [name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
        require(len(metadata) == 1, "wheel_metadata")
        headers = BytesParser().parsebytes(wheel.read(metadata[0]), headersonly=True)
        require(headers.get_all("Name") == ["index-it-mcp"], "wheel_metadata_name")
        versions = headers.get_all("Version", [])
        require(len(versions) == 1 and bool(versions[0]), "wheel_metadata_version")
        return versions[0]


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
            "platform",
        )
    }


MEASURE_INJECTIONS = {
    "packaged": [],
    "scoped": ["writer_barriers", "fixture_store", "fixture_resolver"],
    "staged": ["writer_barriers", "fixture_store", "fixture_resolver"],
    "summary": [
        "writer_barriers", "fixture_store", "fixture_resolver",
        "deterministic_provider", "summary_admission_override",
    ],
}


def measure_marker_rows(*, baseline: bool) -> list[list[str]]:
    return [
        [f"nested/{name}.md", hashlib.sha256(content.encode()).hexdigest()]
        for name in ("alpha", "beta", "gamma")
        for content in [
            (
                f"# Baseline {name}\n\nBaseline material.\n"
                if baseline
                else f"# Updated {name}\n\nChanged fixture material.\n"
            )
        ]
    ]


def verify_measure_case(node: str, observation: Any) -> None:
    scope, timing, arm = MEASURE_CASES[node]
    if scope == "packaged":
        require(
            observation
            == {
                "kind": "retained_entrypoint",
                "protocol": JULY,
                "summary_reachability": "provider_unavailable",
                "exit_status": 0,
                "injections": [],
            }
            and type(observation["exit_status"]) is int,
            "measure_packaged_result",
        )
        return
    wire_keys = {
        "request_id",
        "active_cancel",
        "drained",
        "token_kind",
        "token_zero",
        "target_responses",
        "unrelated_responses",
        "related_notifications",
        "kind",
        "injections",
    }
    if scope == "summary":
        keys(
            observation,
            {
                "fixture_rows",
                "earlier_rows",
                "target_rows",
                "target_at_barrier",
                "target_at_drain",
                "earlier_at_drain",
                "writer_pid",
                "fences",
                "provider_pid",
                "acquired_pid",
                "batch_digests",
                "reader_ids",
            }
            | wire_keys,
        )
    else:
        keys(observation, {
            "baseline", "barrier", "drain", "writer_pid", "blocked_pid", "acquired_pid",
            "file_commits", "publications",
        } | wire_keys)
    require(
        observation["kind"] == "instrumented_writer"
        and observation["injections"] == MEASURE_INJECTIONS[scope],
        "measure_injections",
    )
    require(type(observation["request_id"]) is int and observation["request_id"] == 10
            and observation["active_cancel"] is (arm == "cancel")
            and observation["drained"] is True, "measure_cancel_activity")
    require(observation["token_kind"] == ("int" if scope == "staged" else "str")
            and observation["token_zero"] is (scope == "staged"), "measure_token")
    require(type(observation["target_responses"]) is int
            and observation["target_responses"] == int(arm == "control"), "measure_responses")
    unrelated = observation["unrelated_responses"]
    require(
        type(unrelated) is list
        and len(unrelated) == (3 if scope == "summary" else 4)
        and all(type(count) is int and count == 1 for count in unrelated)
        and type(observation["related_notifications"]) is int
        and observation["related_notifications"] == 0,
        "measure_transcript",
    )
    pids = [observation["writer_pid"], observation["acquired_pid"]]
    if scope == "summary":
        digests = observation["batch_digests"]
        require(type(digests) is list and len(digests) == 3
                and all(is_digest(item) for item in digests)
                and len(set(digests)) == len(digests), "measure_batch_attribution")
        readers = observation["reader_ids"]
        require(type(readers) is list and len(readers) == 3
                and all(is_digest(item, 32) for item in readers)
                and len(set(readers)) == len(readers), "measure_readers")
        fences = observation["fences"]
        require(type(fences) is list and 1 <= len(fences) <= 2, "measure_fence_count")
        for fence in fences:
            keys(fence, {"pid", "batch_digest"}, "measure_fence_fields")
        pids.extend([observation["provider_pid"], *(fence["pid"] for fence in fences)])
    else:
        pids.append(observation["blocked_pid"])
    require(all(type(pid) is int and pid > 0 for pid in pids)
            and len(set(pids)) == len(pids), "measure_fence_attribution")
    if scope == "summary":
        counts = ("fixture_rows", "earlier_rows", "target_rows", "target_at_barrier",
                  "target_at_drain", "earlier_at_drain")
        require(all(type(observation[key]) is int and 0 <= observation[key] <= 10
                    for key in counts), "measure_batch_counts")
        require(observation["fixture_rows"] == 1 and observation["earlier_rows"] >= 2
                and observation["target_rows"] >= 2, "measure_nonempty_batches")
        require(observation["earlier_at_drain"] == observation["earlier_rows"]
                and observation["target_at_barrier"] == 0, "measure_prior_batch")
        require(observation["target_at_drain"] in (0, observation["target_rows"])
                and (arm != "control" or observation["target_at_drain"] == observation["target_rows"]),
                "measure_batch_atomicity")
        committed = 1 + int(observation["target_at_drain"] != 0)
        require(
            [fence["batch_digest"] for fence in fences] == digests[1 : 1 + committed],
            "measure_fence_batch",
        )
        return
    before, during, after = (observation[key] for key in ("baseline", "barrier", "drain"))
    for sample in (before, during, after):
        keys(
            sample,
            {
                "generation",
                "registration",
                "readiness",
                "reader",
                "selected",
                "selected_baseline",
                "stage",
                "stage_generation",
                "promoted",
            },
        )
        require(is_digest(sample["generation"], 32) and is_digest(sample["registration"], 32),
                "measure_generation_identity")
        require(is_digest(sample["reader"], 32), "measure_readers")
        require(type(sample["promoted"]) is bool and sample["readiness"] in {
            "ready", "stale_commit", "index_publication_pending",
        }, "measure_readiness")
        for table in (sample["selected"], sample["selected_baseline"], sample["stage"]):
            if table is None:
                continue
            keys(table, {"count", "digest"})
            require(type(table["count"]) is int and 0 <= table["count"] <= 3
                    and is_digest(table["digest"]), "measure_marker")
    require(scope != "scoped" or before["readiness"] == "ready", "measure_scoped_readiness")
    require(len({sample["registration"] for sample in (before, during, after)}) == 1,
            "measure_registration_changed")
    require(len({sample["reader"] for sample in (before, during, after)}) == 3, "measure_readers")
    require(before["stage"] is None and before["stage_generation"] is None
            and not before["promoted"] and before["selected"]["count"] == 0,
            "measure_baseline")
    expected = {"first_transaction": 0, "committed_stage": 1, "before_publish": 3, "after_publish": 3}
    require(during["stage"] is not None and during["stage"]["count"] == expected[timing],
            "measure_staged_count")
    require(after["promoted"] and after["stage"] == after["selected"]
            and after["selected"]["count"] == 3, "measure_drain_selection")
    updated = measure_marker_rows(baseline=False)
    empty = {"count": 0, "digest": projection_digest([])}
    baseline = {"count": 3, "digest": projection_digest(measure_marker_rows(baseline=True))}
    require(
        before["selected"] == empty
        and before["selected_baseline"] == baseline
        and after["selected_baseline"] == empty
        and during["selected_baseline"] == (empty if during["promoted"] else baseline),
        "measure_baseline_identity",
    )
    stage_digests = {
        0: {empty["digest"]},
        1: {projection_digest([row]) for row in updated},
        3: {projection_digest(updated)},
    }
    require(
        after["stage"]["digest"] == projection_digest(updated)
        and during["stage"]["digest"] in stage_digests[expected[timing]],
        "measure_stage_identity",
    )
    if timing == "after_publish":
        require(during["promoted"] and during["generation"] == after["generation"]
                and during["stage"] == during["selected"] == after["selected"], "measure_post_publish")
    else:
        require(not during["promoted"] and during["generation"] == before["generation"]
                and during["selected"] == before["selected"], "measure_pre_publish")
    require(before["generation"] != after["generation"]
            and during["stage_generation"] == after["stage_generation"] == after["generation"]
            and observation["publications"] == [after["generation"]], "measure_publication")
    require(type(observation["file_commits"]) is int and observation["file_commits"] == 3,
            "measure_file_commits")


def read_measure_storage(root: Path, manifest: dict[str, Any], *, replay: bool = False) -> dict:
    value = load(root / ("pytest-measure-storage.json" if replay else "july-storage.json"))
    keys(value, {"schema", "binding", "cases", "exit_status", "invocation", "captured_ns"})
    require(value["schema"] == "mcp_protocol_july_storage.v2", "measure_storage_schema")
    require(value["binding"] == binding(manifest), "measure_storage_binding")
    require(value["invocation"] == ("replay" if replay else "original"), "measure_storage_invocation")
    require(type(value["exit_status"]) is int and value["exit_status"] == 0, "measure_pytest_exit")
    require(type(value["captured_ns"]) is int and value["captured_ns"] > 0, "measure_storage_time")
    started = private(root / ("driver.started" if replay else "storage.started"))
    require(started.stat().st_mtime_ns <= value["captured_ns"] <= time.time_ns(), "measure_storage_time")
    keys(value["cases"], set(MEASURE_CASES), "measure_case_inventory")
    for node, observation in value["cases"].items():
        verify_measure_case(node, observation)
    for scope, timing, arm in MEASURE_CASES.values():
        if scope == "packaged" or arm != "cancel":
            continue
        name = "summary_batch" if scope == "summary" else scope + "_reindex"
        template = f"tests/test_mcp_sync_cancellation.py::test_{name}_cancellation[{timing}-{{}}]"
        cancel = value["cases"][template.format("cancel")]
        control = value["cases"][template.format("control")]
        if scope == "summary":
            require(all(cancel[key] == control[key]
                        for key in ("fixture_rows", "earlier_rows", "target_rows", "batch_digests")),
                    "measure_control_batch")
        else:
            require(all(cancel[key]["stage"] == control[key]["stage"] for key in ("barrier", "drain")),
                    "measure_control_stage")
    return value


CLIENT_MODE = "client-collection-mode.json"


def client_mode_claim(root: Path, manifest: dict, mode: str) -> dict:
    return {
        "binding": binding(manifest),
        "storage_sha256": digest(root / "july-storage.json"),
        "mode": mode,
    }


def read_client_original(root: Path, manifest: dict[str, Any]) -> dict:
    value = load(root / "client-progress.json")
    storage = read_measure_storage(root, manifest)
    require(
        type(value) is dict and value.get("binding") == binding(manifest), "measure_client_binding"
    )
    require(
        value.get("storage_sha256") == digest(root / "july-storage.json")
        and type(value.get("collected_ns")) is int
        and storage["captured_ns"] < value["collected_ns"] <= time.time_ns(),
        "measure_client_storage_link",
    )
    native = value.get("schema") == "mcp_protocol_client_progress.v2"
    claim = root / CLIENT_MODE
    if claim.exists() or claim.is_symlink():
        require(
            load(claim) == client_mode_claim(root, manifest, "native" if native else value.get("evidence_kind")),
            "measure_client_mode",
        )
    if native:
        verify_native_client(root, manifest, value, storage)
        return value
    keys(value, {
        "schema", "binding", "storage_sha256", "collected_ns", "client", "version",
        "reference", "operation", "evidence_kind", "authority", "disposition",
        "observed_spend_usd", "reason", "owner", "next_condition",
    })
    require(value["schema"] == "mcp_protocol_client_progress.v1", "measure_client_binding")
    started = root / "native-started.json"
    require(not started.exists() and not started.is_symlink(), "measure_client_mode")
    require(all(value[key] == manifest["measure"][key]
                for key in ("client", "reference", "operation", "authority")), "measure_client_identity")
    offline = value["evidence_kind"] == "offline_no_version_probe"
    require((offline or value["evidence_kind"] == "local_version_probe")
            and value["disposition"] == "open",
            "measure_client_unobserved")
    version = value["version"]
    require(version is None or (type(version) is str and re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2}", version)),
            "measure_client_version")
    reason = "native_invocation_not_authorized" if version else "client_version_unavailable"
    if offline:
        require(version is None, "measure_client_version")
        reason = "client_version_probe_skipped"
    require(value["reason"] == reason
            and value["owner"] == "MEASURE implementation lead"
            and value["next_condition"] == "authorized_fixture_july_call_with_native_observers",
            "measure_client_open_details")
    keys(value["observed_spend_usd"], {"client", "indexer"})
    require(all(type(amount) is int and amount == 0 for amount in value["observed_spend_usd"].values()),
            "measure_client_spend")
    return value


def verify_native_client(root: Path, manifest: dict, value: dict, storage: dict) -> None:
    if __package__:
        from . import collect_mcp_client_progress as collector
    else:
        import collect_mcp_client_progress as collector

    keys(
        value,
        {
            "schema",
            "binding",
            "storage_sha256",
            "collected_ns",
            "client",
            "reference",
            "operation",
            "version",
            "evidence_kind",
            "authorization_sha256",
            "launcher_sha256",
            "runs",
            "disposition",
            "reason",
            "owner",
            "next_condition",
        },
    )
    runs = value["runs"]
    require(
        type(runs) is dict
        and set(runs)
        in (
            set(),
            {"feasibility"},
            {"feasibility", "baseline"},
            {"feasibility", "baseline", "probe"},
        ),
        "measure_native_inventory",
    )
    kind = (
        "named_client_instrumented_backend" if "baseline" in runs else "native_feasibility_attempt"
    )
    require(value["evidence_kind"] == kind, "measure_native_kind")
    require(
        all(value[key] == manifest["measure"][key] for key in ("client", "reference", "operation")),
        "measure_client_identity",
    )
    auth = collector.authorization(root, manifest)
    require(
        auth is not None
        and auth["model_authority"] == "approved_subscription_fixture_only"
        and value["version"] == auth["version"]
        and value["authorization_sha256"] == digest(root / "native-authorization.json")
        and value["launcher_sha256"] == digest(collector.LAUNCHER),
        "measure_native_authority",
    )
    started = root / "native-started.json"
    native_start = load(started)
    keys(native_start, {"binding", "authorization_sha256", "storage_sha256", "started_ns"})
    require(
        native_start["binding"] == binding(manifest)
        and native_start["authorization_sha256"] == value["authorization_sha256"]
        and native_start["storage_sha256"] == value["storage_sha256"]
        and type(native_start["started_ns"]) is int
        and storage["captured_ns"] <= native_start["started_ns"] <= value["collected_ns"]
        and started.stat().st_mtime_ns <= value["collected_ns"],
        "measure_native_chronology",
    )
    fixture = collector.fixture_identity(manifest)[0] if runs else None
    arm_ids = set()
    for label, run in runs.items():
        keys(
            run,
            {
                "arm",
                "arm_id",
                "fixture",
                "july_discovery",
                "july_status",
                "legacy",
                "native",
                "work",
                "client_projection",
            },
        )
        require(
            run["client_projection"] == collector.CLIENT_PROJECTION
            and run["fixture"] == fixture
            and all(type(run[key]) is bool for key in ("july_status", "july_discovery", "legacy"))
            and (not run["july_status"] or run["july_discovery"])
            and (run["arm"] == "suppressed" or (label == "probe" and run["arm"] == "emitting")),
            "measure_native_run",
        )
        native = collector.verify_native_observation(run["native"])
        require(native["version"] == value["version"], "measure_native_version")
        if run["work"] is not None:
            collector.verify_backend_work(run["work"], run["arm"])
        collector.verify_call_binding(run, label)
        require(collector.consistent_completion(run), "measure_native_completion")
        require(run["arm_id"] not in arm_ids, "native_arm_reused")
        arm_ids.add(run["arm_id"])

    expected = ("open", "native_run_interrupted")
    if "feasibility" in runs:
        blocker = collector.feasibility_blocker(runs["feasibility"])
        if blocker is not None:
            require(len(runs) == 1, "measure_native_feasibility")
            expected = ("open", blocker)
    if "baseline" in runs:
        baseline, probe = runs["baseline"], runs.get("probe")
        if probe is not None:
            require(
                collector.probe_required(baseline)
                and probe["arm"] == ("emitting" if baseline["work"]["token_type"] else "suppressed"),
                "measure_native_probe",
            )
        if not baseline["july_status"]:
            expected = ("open", "july_status_unavailable")
        else:
            expected = collector.decision(baseline, probe)
            if probe is None and collector.probe_required(baseline):
                expected = ("open", "native_run_interrupted")
    require(
        (value["disposition"], value["reason"]) == expected
        and value["owner"] == "MEASURE implementation lead"
        and value["next_condition"] == collector.MISSING.get(value["reason"]),
        "measure_native_disposition",
    )


MEASURE_NOTE = Path(__file__).resolve().parents[1] / "docs/status/MCP_COMPATIBILITY_EVALUATION.md"


def measure_inputs(root: Path, note: Path) -> dict:
    inputs = {}
    for label, filename in (("storage", "july-storage.json"), ("client", "client-progress.json")):
        try:
            inputs[label] = digest(private(root / filename))
        except OSError, ReceiptError:
            inputs[label] = None
    claim = root / CLIENT_MODE
    if claim.exists() or claim.is_symlink():
        inputs["client_mode"] = digest(private(claim))
    inputs["note"] = digest(note) if note.is_file() and not note.is_symlink() else None
    return inputs


def start_measure(root: Path, manifest: dict, note: Path) -> None:
    started_ns = time.time_ns()
    publish(
        root / "driver.started",
        {
            "binding": binding(manifest),
            "started_ns": started_ns,
            "inputs": measure_inputs(root, note),
        },
    )


def verify_measure_custody(
    root: Path, manifest: dict, note: Path, original: dict, client: dict, replay: dict
) -> None:
    start = load(root / "driver.started")
    keys(start, {"binding", "started_ns", "inputs"})
    require(start["binding"] == binding(manifest), "measure_start_binding")
    require(
        type(start["started_ns"]) is int
        and original["captured_ns"]
        < client["collected_ns"]
        <= start["started_ns"]
        <= replay["captured_ns"]
        <= time.time_ns(),
        "measure_original_chronology",
    )
    inputs = measure_inputs(root, note)
    require(
        all(is_digest(value) for value in inputs.values()) and start["inputs"] == inputs,
        "measure_start_inputs",
    )
    require(
        all(
            path.stat().st_mtime_ns <= start["started_ns"]
            for path in (
                root / "july-storage.json",
                root / "client-progress.json",
                note,
            )
        ),
        "measure_original_chronology",
    )


def verify_measure_controls(root: Path, manifest: dict) -> None:
    for name in MEASURE_CONTROL_GROUPS:
        report = load(root / f"pytest-{name}.json")
        keys(report, {"schema", "binding", "invocation", "cases", "exit_status"})
        require(
            report["schema"] == "mcp_protocol_measure_controls.v1"
            and report["binding"] == binding(manifest)
            and report["invocation"] == name,
            "measure_control_binding",
        )
        require(
            type(report["exit_status"]) is int and report["exit_status"] == 0,
            "measure_control_exit",
        )
        keys(report["cases"], measure_control_nodes(name), "measure_control_inventory")
        for outcome in report["cases"].values():
            require(
                outcome == {"setup": "passed", "call": "passed", "teardown": "passed"},
                "measure_control_outcomes",
            )


def measure_stable_projection(node: str, observation: dict) -> dict:
    scope = MEASURE_CASES[node][0]
    if scope == "packaged":
        return observation
    ignored = {
        "writer_pid",
        "blocked_pid",
        "acquired_pid",
        "provider_pid",
        "reader_ids",
        "fences",
        "publications",
        "baseline",
        "barrier",
        "drain",
    }
    projected = {key: value for key, value in observation.items() if key not in ignored}
    if scope == "summary":
        projected["fences"] = [fence["batch_digest"] for fence in observation["fences"]]
    else:
        for key in ("baseline", "barrier", "drain"):
            projected[key] = {
                field: value
                for field, value in observation[key].items()
                if field not in {"reader", "generation", "registration", "stage_generation"}
            }
    return projected


def projection_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def outcome_id(phase: str, operation: str, mode: str, outcome: str) -> str:
    """Form the shared identifier for a normalized operation outcome."""
    if phase in {"TOOLS", "TASKS"}:
        require(
            outcome_contract(phase, operation, mode, outcome)["criterion"], "outcome_inapplicable"
        )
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
    keys(value, {"offered", "negotiated", "frames", "transport", "handler"}, "legacy_keys")
    require(
        value["transport"] == "locked_sdk_stdio" and value["handler"] == "injected_call_tool",
        "legacy_producer",
    )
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

_SHARED_TOOL_OUTCOMES = frozenset(
    {"invalid_input", "handshake_required", "initialization_error", "dispatch_error"}
)
_TOOL_SPECIFIC_OUTCOMES = {
    "symbol_lookup": {"hit", "not_found", "index_unavailable", "served_stale", "degraded"},
    "search_code": {
        "hit",
        "ready_miss",
        "index_unavailable",
        "served_stale",
        "degraded",
        "semantic_not_ready",
        "semantic_search_failed",
    },
    "get_status": {"success"},
    "list_plugins": {"success"},
    "reindex": MUTATION_OUTCOMES - {"backend_unavailable", "partial_commit"},
    "write_summaries": MUTATION_OUTCOMES | {"index_unavailable"},
    "summarize_sample": {
        "success",
        "scope_refusal",
        "index_unavailable",
        "backend_unavailable",
        "writer_busy",
        "rebuild_in_progress",
    },
    "handshake": {"success", "invalid_input", "handshake_required"},
}
_TASK_METHOD_OUTCOMES = {
    "tasks/get": {
        "success",
        "poll_after_settlement",
        "invalid_id",
        "handshake_required",
        "unknown_method",
    },
    "tasks/list": {"success", "invalid_cursor", "handshake_required", "unknown_method"},
    "tasks/result": {
        "success",
        "waiter_retrieval",
        "expired",
        "safe_error",
        "invalid_id",
        "handshake_required",
        "unknown_method",
    },
    "tasks/cancel": {
        "cancel_accepted",
        "cancel_late",
        "cancel_repeat",
        "invalid_id",
        "handshake_required",
        "unknown_method",
    },
}
_TASK_TOOLS = frozenset({"reindex", "write_summaries"})
_TASK_RPC_ERRORS = frozenset(
    {
        "unknown_method",
        "handshake_required",
        "invalid_id",
        "invalid_cursor",
        "safe_error",
        "cancel_late",
        "cancel_repeat",
        "expired",
    }
)
_TASK_METHOD_CRITERIA = {
    "unknown_method": "EC-TASKS-5",
    "handshake_required": "EC-TASKS-5",
    "invalid_id": "EC-TASKS-4",
    "invalid_cursor": "EC-TASKS-4",
    "safe_error": "EC-TASKS-6",
    "cancel_accepted": "EC-TASKS-1",
    "cancel_late": "EC-TASKS-1",
    "cancel_repeat": "EC-TASKS-1",
}


def outcome_contract(phase: str, operation: str, mode: str, outcome: str) -> dict:
    """Return the owning criterion and evidence requirements for a shared outcome."""
    criterion = None
    envelope = "tool_result"
    required = {"packaged_stdio"}
    reason = "outcome is outside the operation's frozen branch inventory"
    if (
        phase in {"TOOLS", "TASKS"}
        and operation in _TASK_TOOLS
        and mode == "task"
        and outcome == "capacity"
    ):
        # TOOLS owns the tool-result shape. TASKS owns its checkpoint replay.
        criterion = "EC-TOOLS-3" if phase == "TOOLS" else "EC-TASKS-4"
        required.add("pmcp_consumer")
    elif phase == "TOOLS" and mode == "sync":
        if (operation, outcome) in {
            ("tools/call", "unknown_name"),
            ("unknown_rpc_method", "unknown_method"),
        }:
            criterion = "EC-TOOLS-3"
            envelope = "rpc_error"
            required.add("pmcp_consumer")
        elif operation in _TOOL_SPECIFIC_OUTCOMES:
            allowed = _TOOL_SPECIFIC_OUTCOMES[operation]
            if operation != "handshake":
                allowed = allowed | _SHARED_TOOL_OUTCOMES
            if outcome in allowed and outcome != "cancelled":
                criterion = (
                    "EC-TOOLS-5"
                    if outcome in {"handshake_required", "invalid_input"}
                    else "EC-TOOLS-2" if operation == "search_code" else "EC-TOOLS-1"
                )
            elif operation == "handshake" and outcome in _SHARED_TOOL_OUTCOMES:
                reason = "handshake returns before shared setup and dispatch"
    elif phase == "TASKS":
        if operation in _TASK_METHOD_OUTCOMES and mode == "task":
            if outcome in _TASK_METHOD_OUTCOMES[operation]:
                criterion = _TASK_METHOD_CRITERIA.get(outcome, "EC-TASKS-2")
                envelope = "rpc_error" if outcome in _TASK_RPC_ERRORS else "rpc_result"
                if operation == "tasks/result" and outcome in {"success", "waiter_retrieval"}:
                    envelope = "tool_result"
                required.add("pmcp_consumer")
        elif (
            operation in _TOOL_SPECIFIC_OUTCOMES and mode == "task" and outcome == "forbidden_mode"
        ):
            if operation not in _TASK_TOOLS:
                criterion = "EC-TASKS-4"
                envelope = "rpc_error"
                required.add("pmcp_consumer")
        elif operation in _TASK_TOOLS:
            if mode == "task" and outcome == "success":
                return {
                    "criterion": "EC-TASKS-2",
                    "envelope": "rpc_result",
                    "required_kinds": ("packaged_stdio",),
                    "pmcp_checkpoints": (),
                    "unreachable_reason": None,
                }
            if mode == "task_result" and outcome in (
                _TOOL_SPECIFIC_OUTCOMES[operation] | _SHARED_TOOL_OUTCOMES
            ) - {"handshake_required", "initialization_error", "invalid_input"}:
                criterion = "EC-TASKS-3"
                required.add("independent_storage")
            elif mode == "task" and outcome in {"draining", "readmitted"}:
                criterion = "EC-TASKS-2"
                required.add("independent_storage")
            elif mode == "task" and operation == "reindex" and outcome == "checkpoint_owner":
                criterion = "EC-TASKS-7"
                required.add("independent_storage")
            elif outcome == "checkpoint_owner":
                reason = "the reindex writer owns the reindex checkpoint"
        elif operation in CATALOG and mode == "task_result":
            reason = "the catalog operation cannot create a task"
    if criterion is None:
        if outcome == "capacity":
            reason = "capacity is checked when an eligible tool creates a task"
        return {
            "criterion": None,
            "envelope": None,
            "required_kinds": (),
            "pmcp_checkpoints": (),
            "unreachable_reason": reason,
        }
    if (
        operation in {"reindex", "write_summaries", "summarize_sample"}
        and outcome in MUTATION_OUTCOMES
    ):
        required.add("independent_storage")
    checkpoints = ()
    if "pmcp_consumer" in required:
        checkpoints = ("before", "after-tools") if phase == "TOOLS" else ("after-tasks",)
        if phase == "TASKS" and outcome == "capacity":
            checkpoints = ("before", "after-tools", "after-tasks")
    return {
        "criterion": criterion,
        "envelope": envelope,
        "required_kinds": tuple(sorted(required)),
        "pmcp_checkpoints": checkpoints,
        "unreachable_reason": None,
    }


@dataclass(frozen=True)
class OutcomeContext:
    run: str
    case: str
    frame: int
    request: str
    checkpoint: str
    protocol: str
    fixture_variant: str
    pmcp_disposition: str | None = None


@dataclass(frozen=True)
class OutcomeWitness:
    kind: str
    context: OutcomeContext
    phase: str
    operation: str
    mode: str
    outcome: str
    injected_components: tuple[str, ...] = ()


def valid_outcome_context(context: OutcomeContext) -> bool:
    return (
        type(context.frame) is int
        and context.frame > 0
        and all(
            isinstance(value, str) and value.strip()
            for value in (
                context.run, context.case, context.request, context.checkpoint,
                context.protocol, context.fixture_variant,
            )
        )
    )


def verify_outcome_links(
    phase: str,
    operation: str,
    mode: str,
    outcome: str,
    criterion: str,
    envelope: str,
    witness_ids: dict[str, str],
    witnesses: dict[str, OutcomeWitness],
    context: OutcomeContext,
    tools_sync_id: str | None = None,
    *,
    tools_sync_context: OutcomeContext | None = None,
    tools_baseline_context: OutcomeContext | None = None,
    tools_checkpoint_context: OutcomeContext | None = None,
    injected_components: tuple[str, ...] = (),
) -> None:
    """Validate a candidate using independently admitted comparison contexts.

    A capacity replay links both prior TOOLS consumer measurements.
    Each consumer disposition is assessed in its own checkpoint context.
    """
    contract = outcome_contract(phase, operation, mode, outcome)
    require(contract["criterion"] is not None, "outcome_inapplicable")
    require(criterion == contract["criterion"], "outcome_criterion")
    require(envelope == contract["envelope"], "outcome_envelope")
    require(valid_outcome_context(context), "outcome_frame")
    required = set(contract["required_kinds"])
    checkpoints = contract["pmcp_checkpoints"]
    comparison_roles = dict(zip(
        ("pmcp_baseline", "pmcp_after_tools"),
        checkpoints[:-1],
    ))
    comparisons = {
        "pmcp_baseline": tools_baseline_context,
        "pmcp_after_tools": tools_checkpoint_context,
    }
    required.update(comparison_roles)
    if injected_components:
        require(
            type(injected_components) is tuple
            and all(
                type(component) is str and re.fullmatch(r"[a-zA-Z0-9_.]+", component)
                for component in injected_components
            ),
            "outcome_injected_components",
        )
        required.add("injected_handler")
    require(witness_ids.keys() == required, "outcome_evidence_kinds")
    require(
        all(
            type(item) is str and re.fullmatch(r"[a-zA-Z0-9_./-]+", item)
            for item in witness_ids.values()
        )
        and len(set(witness_ids.values())) == len(witness_ids),
        "outcome_witness_ids",
    )
    if checkpoints:
        require(context.checkpoint == checkpoints[-1], "outcome_pmcp_context")
    runs = {context.run}
    for role, comparison in comparisons.items():
        if role not in comparison_roles:
            require(comparison is None, "outcome_pmcp_context")
            continue
        require(
            comparison is not None
            and valid_outcome_context(comparison)
            and comparison.checkpoint == comparison_roles[role]
            and comparison.run not in runs
            and comparison.protocol == context.protocol
            and comparison.fixture_variant == context.fixture_variant,
            "outcome_pmcp_context",
        )
        runs.add(comparison.run)
    for kind, witness_id in witness_ids.items():
        is_comparison = kind in comparison_roles
        expected = comparisons[kind] if is_comparison else context
        witness_kind = "pmcp_consumer" if is_comparison else kind
        witness_phase = "TOOLS" if is_comparison else phase
        require(expected is not None and valid_outcome_context(expected), "outcome_frame")
        if witness_kind == "pmcp_consumer":
            require(
                expected.pmcp_disposition in {"local", "forwarded", "unexposed"},
                "outcome_pmcp_context",
            )
        else:
            expected = replace(expected, pmcp_disposition=None)
        witness = witnesses.get(witness_id)
        require(
            witness is not None and valid_outcome_context(witness.context)
            and witness
            == OutcomeWitness(
                witness_kind, expected, witness_phase, operation, mode, outcome,
                injected_components if kind == "injected_handler" else (),
            ),
            "outcome_witness_link",
        )
    parity = (
        phase == "TASKS"
        and mode == "task_result"
        and outcome_contract("TOOLS", operation, "sync", outcome)["criterion"] is not None
    )
    if parity:
        sync = witnesses.get(tools_sync_id) if tools_sync_id is not None else None
        require(
            tools_sync_id == outcome_id("TOOLS", operation, "sync", outcome)
            and tools_sync_context is not None
            and valid_outcome_context(tools_sync_context)
            and tools_sync_context.run != context.run
            and tools_sync_context.protocol == context.protocol
            and tools_sync_context.fixture_variant == context.fixture_variant
            and tools_sync_context.checkpoint == "after-tools"
            and tools_sync_context.pmcp_disposition is None
            and sync is not None
            and valid_outcome_context(sync.context)
            and sync == OutcomeWitness(
                "packaged_stdio", tools_sync_context, "TOOLS", operation, "sync", outcome
            ),
            "outcome_tools_sync",
        )
    else:
        require(tools_sync_id is None and tools_sync_context is None, "outcome_tools_sync")


STORAGE_LINKS = (
    ("transitions", [1, 2, 3], "before", "repository", "missing_index", None),
    ("transitions", [6, 7, 8, 9], "before", "repository", "missing_index", None),
    ("transitions", [10, 11, 12, 13], "after", "repository", "ready", 1),
    ("queries", [3], "after", "repository", "ready", 1),
    ("mutations", [1], "before", "target", "ready", 1),
    ("mutations", [1], "after", "target", "ready", 2),
    ("mutations", [3], "before", "target", "ready", 2),
    ("mutations", [3], "after", "target", "ready", 3),
)
WIRE_CRITERIA = {
    "july_discover": "EC-WIRE-1",
    "july_symbol": "EC-WIRE-1",
    "july_lexical_hit": "EC-WIRE-1",
    "july_ready_miss": "EC-WIRE-1",
    "july_sibling_refusal": "EC-WIRE-1",
    "july_offer_retry": "EC-WIRE-2",
    "july_first_call": "EC-WIRE-2",
    "november_fresh": "EC-WIRE-1",
    "july_catalog_transitions": "EC-WIRE-3",
    "july_sync_mutations": "EC-WIRE-3",
    "july_stream_discipline": "EC-WIRE-3",
}
STORAGE_SYMBOLS = {
    "target": "deb40d643ae7919512115470998aca91a7b690449fa067a3fd74d94bfbc4dfe3",
    "comparator": "02a14eaef11d95f7e677edd2d52f76ba91f70f41ce7c0fb662e5c308748400f7",
}
STORAGE_READ_POSITIONS = (0, 7, 10, 3, 0, 1, 2, 3)


def storage_id(session: str, frame: int, timing: str) -> str:
    return f"storage/{session}/{frame}/{timing}"


def integer_frames(value: Any) -> bool:
    return type(value) is list and all(type(frame) is int for frame in value)


def wire_case(name: str, storage: list[dict]) -> dict:
    session, frames = WIRE_CASES[name]
    numbers = [number for number, _ in frames]
    ids = [
        item["witness_id"]
        for item in storage
        if item["session"] == session and set(item["frames"]).issubset(numbers)
    ]
    return {
        "case_id": name,
        "criterion": WIRE_CRITERIA[name],
        "evidence_kind": "packaged_stdio",
        "protocol": "2025-11-25" if session == "november" else JULY,
        "session": session,
        "frames": numbers,
        "witness_ids": ids,
    }


def verify_storage(witnesses: Any, sessions: dict) -> None:
    require(
        type(witnesses) is list and len(witnesses) == len(STORAGE_LINKS),
        "storage_witness_count",
    )
    for witness, expected, read_after in zip(
        witnesses, STORAGE_LINKS, STORAGE_READ_POSITIONS, strict=True
    ):
        keys(
            witness,
            {
                "kind",
                "session",
                "frames",
                "timing",
                "scope",
                "state",
                "generation",
                "symbols",
                "pid",
                "witness_id",
                "read_after",
            },
            "storage_keys",
        )
        session, frames, timing, scope, state, generation = expected
        require(
            integer_frames(witness["frames"])
            and (witness["session"], witness["frames"], witness["timing"], witness["scope"])
            == (session, frames, timing, scope)
            and witness["kind"] == "independent_storage"
            and type(witness["pid"]) is int
            and witness["pid"] == sessions[session]["identity"]["pid"]
            and witness["witness_id"] == storage_id(session, frames[0], timing)
            and type(witness["read_after"]) is int
            and witness["read_after"] == read_after,
            "storage_link",
        )
        require(
            witness["state"] == state
            and witness["generation"] == generation
            and type(witness["generation"]) is type(generation),
            "storage_generation",
        )
        symbols = witness["symbols"]
        if state == "ready":
            require(symbols == STORAGE_SYMBOLS, "storage_symbols")
        else:
            require(symbols == {}, "storage_symbols")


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
            "storage",
            "cases",
            "witnesses",
        },
    )
    require(wire["schema"] == "mcp_protocol_wire.v1", "wire_schema")
    require(wire["binding"] == binding(manifest), "wire_binding")
    for field in ("started_ns", "elapsed_ns"):
        require(type(wire[field]) is int and wire[field] > 0, "wire_timestamp")
    wheel = private(Path(manifest["wheel"]))
    require(digest(wheel) == manifest["wheel_sha256"], "wheel_digest")
    expected_version = wheel_version(wheel)
    _verify_identity(wire["probe"], expected_version)
    require(
        wire["witnesses"]
        == {
            "sibling_common_dir": True,
            "default_ready_after_sibling": True,
            "wrong_interpreter": "identity_prefix",
            "missing_cap": "identity_caps",
        }
        and wire["witnesses"]["sibling_common_dir"] is True
        and wire["witnesses"]["default_ready_after_sibling"] is True,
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
        _verify_identity(session["identity"], expected_version)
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
    verify_storage(wire["storage"], wire["sessions"])
    require(type(wire["cases"]) is list and len(wire["cases"]) == len(PACKAGED), "wire_cases")
    for name, case in zip(PACKAGED, wire["cases"], strict=True):
        label, frames = WIRE_CASES[name]
        require(
            case == wire_case(name, wire["storage"]) and integer_frames(case["frames"]),
            "wire_case_binding",
        )
        for number, envelope in frames:
            require(
                wire["sessions"][label]["frames"][number - 1]["envelope"] == envelope,
                "wire_case_envelope",
            )


def _verify_identity(value: Any, expected_version: str) -> None:
    keys(value, {"origin", "python", "versions", "workers", "memory_bytes", "rss_bytes", "pid"})
    require(value["origin"] == "retained_venv", "identity_origin")
    _verify_versions(value)
    require(value["versions"]["index-it-mcp"] == expected_version, "identity_package")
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
    expected_commits = (
        None if (session, index) in {("transitions", 10), ("mutations", 1), ("mutations", 3)} else 0
    )
    require(
        type(frame["commit_count"]) is type(expected_commits)
        and frame["commit_count"] == expected_commits,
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
            and projection_digest(shape)
            == projection_digest({"code": -32022, "request_matches": True, "supports_july": True}),
            "retry_error",
        )
    elif method == "tools/call":
        require(frame["envelope"] == "tool_result", "tool_envelope")
        values = {
            "isError": frame["outcome"] in {"handshake_required", "index_unavailable"},
            "text": "json",
            "structured": True,
        }
        if frame["outcome"] == "ready_miss":
            values.update({"readiness": "ready", "results_count": 0})
        require(projection_digest(shape) == projection_digest(values), "tool_shape")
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
    require(
        {path.name for path in root.glob("pytest-*.json")}
        == {f"pytest-{name}.json" for name in PYTEST_INVOCATIONS},
        "pytest_invocations",
    )
    for name, kinds in PYTEST_INVOCATIONS.items():
        path = root / f"pytest-{name}.json"
        report = load(path)
        keys(report, {"schema", "binding", "cases", "invocation", "selectors", "exit_status"})
        require(report["schema"] == "mcp_protocol_pytest.v1", "pytest_schema")
        require(report["binding"] == binding(manifest), "pytest_binding")
        require(report["invocation"] == name, "pytest_invocation")
        require(report["selectors"] == list(invocation_selectors(name)), "pytest_selectors")
        require(type(report["exit_status"]) is int and report["exit_status"] == 0, "pytest_status")
        require(type(report["cases"]) is list and report["cases"], "pytest_empty")
        expected = {(kind, case): node for kind in kinds for case, node in TESTS[kind].items()}
        seen = set()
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
            identity = (kind, case_id)
            require(
                type(case["nodeid"]) is str and expected.get(identity) == case["nodeid"],
                "pytest_nodeid",
            )
            require(identity not in seen, "duplicate_case")
            require(case["selected"] is True and case["outcome"] == "passed", "pytest_outcome")
            require(
                case["polarity"]
                == ("negative_control" if kind == "checker_control" else "positive"),
                "pytest_polarity",
            )
            verify_test_observation(case_id, case["observation"])
            seen.add(identity)
        require(seen == expected.keys(), "pytest_missing_cases")


def development_version() -> str:
    metadata = Path(__file__).resolve().parents[1] / "pyproject.toml"
    return tomllib.loads(metadata.read_text(encoding="utf-8"))["project"]["version"]


def verify_test_observation(case: str, observation: Any) -> None:
    era = case.removeprefix("legacy_")
    if era in LEGACY:
        verify_legacy_inventory(observation, era)
    elif case == "development_child_identity":
        keys(observation, {
            "origin", "python", "versions", "workers", "memory_bytes", "diagnostic_observed"
        }, "development_identity_keys")
        require(observation["origin"] == "development_checkout", "development_origin")
        require(observation["diagnostic_observed"] is True, "development_diagnostic")
        _verify_versions(observation)
        require(
            observation["versions"]["index-it-mcp"] == development_version(),
            "development_version",
        )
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


def audit_fixture_tree(scratch: Path, inputs: frozenset[Path] = frozenset()) -> None:
    """Reject diagnostic files and payloads in transient fixtures before deletion."""
    private(scratch, directory=True)
    for path in scratch.rglob("*"):
        if path in inputs:
            continue
        require(path.suffix not in {".log", ".out", ".err"}, "fixture_diagnostic_sink")
        if path.is_symlink():
            require(path.resolve().is_relative_to(scratch), "fixture_external_link")
        elif path.is_file():
            content = path.read_bytes()
            require(
                not any(marker in content for marker in DIAGNOSTIC_MARKERS),
                "fixture_diagnostic_content",
            )


def clean_pytest_scratch(root: Path, scratch: Path) -> None:
    require(scratch.parent == root and scratch.name.startswith("pytest-scratch."), "pytest_scratch")
    private(scratch, directory=True)
    try:
        audit_fixture_tree(scratch)
    finally:
        shutil.rmtree(scratch)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "preflight",
            "verify",
            "audit",
            "clean-pytest",
            "check-storage-original",
            "check-client-original",
            "require-observation",
            "decision",
            "start-measure",
        ),
    )
    parser.add_argument("observation", nargs="?", choices=("client-progress.json",))
    parser.add_argument("--phase", choices=(PHASE, "MEASURE"), required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    try:
        require((args.observation is not None) == (args.command == "require-observation"),
                "observation_selector")
        if args.phase == PHASE:
            require(args.command in {"preflight", "verify", "audit", "clean-pytest"}, "phase_command")
        if args.command == "clean-pytest":
            clean_pytest_scratch(args.root, args.scratch)
        elif args.command == "audit":
            require(args.manifest.parent == args.root, "manifest_location")
            admitted = load(args.manifest)
            inputs = {args.manifest}
            authorization = args.root / "native-authorization.json"
            if args.phase == "MEASURE" and authorization.exists():
                authorization_record = load(authorization)
                require(
                    authorization_record.get("schema") == "mcp_measure_native_authorization.v1"
                    and authorization_record.get("binding") == binding(admitted),
                    "measure_native_audit_input",
                )
                inputs.add(authorization)
            audit_outputs(
                args.root,
                frozenset(inputs),
                (
                    args.root,
                    Path(__file__).resolve().parents[1],
                    Path(admitted["source_checkout"]),
                    Path(admitted["install_root"]),
                ),
            )
        else:
            manifest = preflight(args.manifest, args.root, args.phase)
            if args.command == "start-measure":
                start_measure(args.root, manifest, MEASURE_NOTE)
            elif args.command == "check-storage-original":
                read_measure_storage(args.root, manifest)
            elif args.command == "check-client-original":
                read_client_original(args.root, manifest)
            elif args.command == "decision":
                print(read_client_original(args.root, manifest)["disposition"])
                return 0
            elif args.command == "require-observation":
                require(read_client_original(args.root, manifest)["disposition"] != "open",
                        "measure_client_open")
            elif args.command == "verify" and args.phase == "MEASURE":
                replay = read_measure_storage(args.root, manifest, replay=True)
                verify_measure_controls(args.root, manifest)
                original = read_measure_storage(args.root, manifest)
                for node, result in original["cases"].items():
                    require(
                        measure_stable_projection(node, result)
                        == measure_stable_projection(node, replay["cases"][node]),
                        "measure_replay_projection",
                    )
                client = read_client_original(args.root, manifest)
                verify_measure_custody(args.root, manifest, MEASURE_NOTE, original, client, replay)
                require(client["disposition"] != "open", "measure_client_open")
            elif args.command == "verify":
                verify_wire(args.root, manifest)
                verify_pytest(args.root, manifest)
    except ReceiptError as exc:
        print(f"{args.phase} receipt rejected ({exc})", file=sys.stderr)
        return 1
    except Exception:
        print(f"{args.phase} receipt rejected (unreadable_or_malformed)", file=sys.stderr)
        return 1
    print(f"{args.phase} {args.command} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
