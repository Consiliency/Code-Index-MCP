#!/usr/bin/env python3
"""Private, fail-closed input and receipt checks for the WIRE phase.

Only the current form of each receipt is accepted. Verify older evidence with the
checker at the revision its manifest names; `docs/operations/v13-release.md` lists
the forms that changed.
"""

from __future__ import annotations

import argparse
import base64
import csv
from email.parser import BytesParser
import hashlib
from datetime import datetime, timezone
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
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable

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
    if name in TASKS_SELECTORS:
        return TASKS_SELECTORS[name]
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
            # Kernel write timestamps may lag the capture clock by a tick.
            # Set the actual publication time before making this file visible.
            written_ns = time.time_ns()
            os.utime(stream.fileno(), ns=(written_ns, written_ns))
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
    invocations = {
        PHASE: PYTEST_INVOCATIONS, "MEASURE": MEASURE_SELECTORS, "TASKS": TASKS_SELECTORS,
        "CLAIMS": claims_selectors("final"),
    }[phase]
    for invocation in invocations:
        for selector in (invocations[invocation] if phase == "CLAIMS" else invocation_selectors(invocation)):
            directory = (root / selector.split("::", 1)[0]).parent
            while directory != tests:
                conftest_dirs.add(directory)
                directory = directory.parent
    for directory in conftest_dirs:
        path = directory / "conftest.py"
        require(not path.exists() and not path.is_symlink(), "verifier_conftest")
    files = VERIFIER_FILES if phase in {PHASE, "CLAIMS"} else VERIFIER_FILES | MEASURE_FILES
    if phase in {"CLAIMS", "MEASURE"}:
        files |= {
            "scripts/claims_evidence.py", "scripts/claims_successor.py", "scripts/claims_progress.py",
            "scripts/collect_mcp_client_progress.py", "scripts/validate_mcp_measure_note.py",
        }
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
            "baml_sdk",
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
    b"TASKS_PRIVATE_WORKER_SENTINEL",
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


def verify_wheel_and_lock(source: Path, record: dict[str, Any]) -> None:
    """Verify original wheel members and locked dependency versions without installing."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    if __package__:
        from .release_smoke import validate_wheel_source
    else:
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


def verify_environments(
    source: Path, verifier: Path, install: Path, record: dict[str, Any]
) -> None:
    verify_wheel_and_lock(source, record)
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


def validate_run_manifest(manifest: dict, phase: str) -> None:
    """Apply the same static intake checks to retained and live manifests."""
    new_tasks = phase == "TASKS" and manifest.get("schema") == "mcp_protocol_run.v2"
    new_measure = phase == "MEASURE" and manifest.get("schema") == "mcp_protocol_run.v2"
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
        } | {"MEASURE": {"measure"}, "TASKS": {"tasks"},
             "CLAIMS": {"candidate_tree"}}.get(phase, set())
        | ({"inventory_revision"} if new_tasks else set())
        | ({"qualified_wire"} if new_measure else set()),
        "manifest_fields",
    )
    require(
        (new_tasks or new_measure or manifest["schema"] == "mcp_protocol_run.v1")
        and manifest["phase"] == phase,
        "manifest_schema",
    )
    if new_tasks:
        tasks_collection_pins(manifest)
    require(is_digest(manifest["nonce"], 32), "manifest_nonce")
    require(
        manifest["owner"] == os.getuid() and manifest["authority"] == "disposable_local_fixture",
        "manifest_authority",
    )
    for key in ("lock_sha256", "fixture_sha256", "config_sha256", "wheel_sha256"):
        require(is_digest(manifest[key]), "manifest_digest")
    require(is_digest(manifest["source_revision"], 40), "source_revision")
    require(is_digest(manifest["verifier_revision"], 40), "verifier_revision")
    require(type(manifest["verifier_python"]) is str and
            Path(manifest["verifier_python"]).is_absolute(), "verifier_python")
    require(type(manifest["source_checkout"]) is str, "source_path")
    source = Path(manifest["source_checkout"])
    require(source.is_absolute() and source.resolve() == source, "source_path")


def preflight(manifest_path: Path, root: Path, phase: str = PHASE) -> dict[str, Any]:
    private(root, directory=True)
    require(manifest_path.parent == root, "manifest_location")
    manifest = load(manifest_path)
    validate_run_manifest(manifest, phase)
    new_tasks = phase == "TASKS" and manifest["schema"] == "mcp_protocol_run.v2"
    new_measure = phase == "MEASURE" and manifest["schema"] == "mcp_protocol_run.v2"
    verifier = Path(__file__).resolve().parents[1]
    source = Path(manifest["source_checkout"])
    verify_external_root(root, source, verifier)
    verify_checkout(verifier, manifest["verifier_revision"], phase)
    if new_tasks:
        claims_git("merge-base", "--is-ancestor", TASKS_INVENTORY_REVISION, manifest["verifier_revision"])
    verify_source(source, manifest)
    if phase == "CLAIMS":
        if __package__:
            from .installed_runtime_smoke import COMPARATOR_SOURCE, SOURCE
        else:
            from installed_runtime_smoke import COMPARATOR_SOURCE, SOURCE
        require(
            manifest["verifier_revision"] == manifest["source_revision"]
            and manifest["candidate_tree"] == claims_git("rev-parse", "HEAD^{tree}").decode().strip()
            and manifest["fixture_sha256"] == projection_digest([SOURCE, COMPARATOR_SOURCE])
            and manifest["config_sha256"] == projection_digest(CAPS),
            "claims_candidate_binding",
        )
    require(manifest["platform"] == [platform.system(), platform.machine()], "platform")
    require(manifest["caps"] == CAPS, "manifest_caps")
    require(
        manifest["scenarios"] == (
            {kind: list(ids) for kind, ids in SCENARIOS.items()} if phase == PHASE
            else {"packaged": [*PACKAGED, *CLAIMS_DECLARATIONS]} if phase == "CLAIMS"
            else {"measure_storage": list(MEASURE_CASES)} if phase == "MEASURE"
            else {name: list(selectors) for name, selectors in TASKS_SELECTORS.items()}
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
        if new_measure:
            if __package__:
                from . import claims_evidence
            else:
                import claims_evidence
            claims_evidence.qualified_wire(manifest, root)
        else:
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
    call_ids = set()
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
        if run["work"] is not None:
            require(native["call_sha256"] not in call_ids, "native_call_reused")
            call_ids.add(native["call_sha256"])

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


def measure_note_path(root: Path, manifest: dict) -> Path:
    """Keep the successor projection outside the frozen historical evaluation."""
    if manifest["schema"] == "mcp_protocol_run.v2":
        return private(private(root.parent, directory=True) / "note.md")
    return MEASURE_NOTE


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
    prefix = "tools" if phase == "TOOLS" else phase
    return f"{prefix}.{operation}.{mode}.{outcome}"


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
_TOOLS_EFFECT_WITNESSES = {
    ("search_code", "overwrite"): "injected_handler",
    ("get_status", "cold_effects"): "packaged_stdio",
    ("reindex", "replacement"): "packaged_stdio",
    ("write_summaries", "overwrite"): "injected_handler",
    ("summarize_sample", "overwrite"): "injected_handler",
    ("summarize_sample", "fallback_without_persistence"): "injected_handler",
}
_TOOLS_SEARCH_FAILURES = {
    "service_timeout",
    "service_exception",
    "invalid_category",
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
        if (operation, outcome) == ("tools_list", "catalog"):
            criterion = "EC-TOOLS-1"
            envelope = "rpc_result"
        elif (operation, outcome) in _TOOLS_EFFECT_WITNESSES:
            criterion = "EC-TOOLS-4"
            required = {_TOOLS_EFFECT_WITNESSES[operation, outcome], "independent_storage"}
        elif operation == "search_code" and outcome in _TOOLS_SEARCH_FAILURES:
            criterion = "EC-TOOLS-2"
            required = {"injected_handler"}
        elif (operation, outcome) in {
            ("summarize_sample", "mixed_file_failure"),
            ("summarize_sample", "batch_failure_recovery"),
        }:
            criterion = "EC-TOOLS-1"
            required = {"injected_handler"}
        elif (operation, outcome) in {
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
            elif operation != "handshake" and outcome == "empty_response":
                criterion = "EC-TOOLS-1"
                required = {"injected_handler"}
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
    if "injected_handler" in required:
        require(injected_components, "outcome_injected_components")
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


CLAIMS_DECLARATIONS = {
    "july_tasks_undeclared": ({}, None),
    "july_tasks_unsupported_declaration": (
        {"extensions": {"io.modelcontextprotocol/tasks": {}}}, None,
    ),
    "july_tasks_obsolete_param": ({}, {"ttl": 60_000}),
}


def verify_claims_declarations(wire: dict, manifest: dict, package_version: str) -> None:
    session = wire["sessions"]["july_declarations"]
    require(type(wire["declarations"]) is list
            and len(wire["declarations"]) == len(CLAIMS_DECLARATIONS), "claims_declaration_cases")
    for index, (case_id, expected) in enumerate(CLAIMS_DECLARATIONS.items(), 1):
        capabilities, task = expected
        frame = session["frames"][index - 1]
        request = {
            "offer": JULY, "client": {"name": "wire-probe", "version": "0"},
            "capabilities": capabilities, "task_present": task is not None, "task": task,
        }
        response = {
            "resultType": "complete", "server": {
                "name": "code-index-mcp-fast-search", "version": package_version,
            },
            "text_matches": True, "fixture_hit": True, "task_free": True,
        }
        observation = {
            "case_id": case_id, "evidence_kind": "packaged_stdio",
            "session": "july_declarations", "request": request, "response": response,
            "frame_sha256": projection_digest(frame),
        }
        observation["observation_id"] = projection_digest([binding(manifest), observation])
        require(projection_digest(wire["declarations"][index - 1]) == projection_digest(observation),
                "claims_declaration_observation")


def verify_wire(root: Path, manifest: dict[str, Any]) -> None:
    path = root / "wire.json"
    require(path.exists(), "missing_wire")
    wire = load(path)
    claims = manifest["phase"] == "CLAIMS"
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
        } | ({"declarations"} if claims else set()),
    )
    schema = "mcp_protocol_claims_wire.v1" if claims else "mcp_protocol_wire.v1"
    require(wire["schema"] == schema, "wire_schema")
    expected_binding = binding(manifest)
    if claims:
        expected_binding["candidate_tree"] = manifest["candidate_tree"]
    require(wire["binding"] == expected_binding, "wire_binding")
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
    methods_by_session = dict(SESSION_METHODS)
    if claims:
        methods_by_session["july_declarations"] = ["tools/call"] * len(CLAIMS_DECLARATIONS)
    keys(wire["sessions"], set(methods_by_session))
    pids = {wire["probe"]["pid"]}
    for name, methods in methods_by_session.items():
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
                == outcome_id(manifest["phase"], frame["operation"], "sync", frame["outcome"]),
                "frame_outcome_id",
            )
            if frame["envelope"] == "tool_result":
                tools.append((frame["operation"], frame["outcome"]))
        require(
            tools == (
                [("search_code", "hit")] * len(CLAIMS_DECLARATIONS) if name == "july_declarations"
                else list(zip(TOOL_OPERATIONS[name], TOOL_OUTCOMES[name], strict=True))
            ),
            f"{name}_outcomes",
        )
    if claims:
        verify_claims_declarations(wire, manifest, expected_version)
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
    variant = {
        ("mutations", 3): "obsolete_task",
        ("july_declarations", 2): "unsupported_declaration",
        ("july_declarations", 3): "obsolete_task",
    }.get((session, index), "ordinary")
    require(frame["variant"] == variant, "frame_variant")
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


def audit_fixture_tree(
    scratch: Path, inputs: frozenset[Path] = frozenset(), *, allow_discard_sink: bool = False,
) -> None:
    """Reject diagnostic files and payloads in transient fixtures before deletion."""
    private(scratch, directory=True)
    for path in scratch.rglob("*"):
        if path in inputs:
            continue
        if allow_discard_sink and path.is_symlink() and path.readlink() == Path(os.devnull):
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


def clean_pytest_scratch(root: Path, scratch: Path, *, allow_discard_sink: bool = False) -> None:
    require(scratch.parent == root and scratch.name.startswith("pytest-scratch."), "pytest_scratch")
    private(scratch, directory=True)
    try:
        audit_fixture_tree(scratch, allow_discard_sink=allow_discard_sink)
    finally:
        shutil.rmtree(scratch)


PMCP_PROTOCOL = "2025-11-25"
PMCP_SERVER = "tools-fixture"
TOOLS_ORIGINAL_BEFORE_SHA256 = "f89cdd38f446f33938108596a688298e4ecc6f388635a370ec42176c12bb4106"
TOOLS_ORIGINAL_GATEWAY_DEPENDENCIES_SHA256 = (
    "79e122f5678256e9c2ae9e97c6a3f3be6381bdd61d4138a264b12c24e472dcf0"
)
TOOLS_RETROSPECTIVE_BASELINE_SHA256 = "ab5210f52b17f540b68c703d0a751398c77f0401f3bc02d275a9dafbf07c655e"
# Original candidate capture from hosted run 46991298781. The collector is
# independently pinned so a newer verifier can replay the exact archived wheel.
TOOLS_ARCHIVED_SUPPLEMENT_SHA256 = "ce79c1fabf77ceabc0c34c2eb0a622c252b2dbea6ef9c4304b26f385f0f95adf"
TOOLS_ARCHIVED_SUPPLEMENT_COLLECTOR = "89c21290951ab2aef87f647b0e4d8f272907170e"
TOOLS_ARCHIVED_SUPPLEMENT_ENTRYPOINT_SHA256 = "c2dfbc6bdbde9b2ea6cc53c0b09db3f6475b7ba6a7a436b1c4fb2302e438a7c4"
PMCP_CASE_WRAPPERS = {
    "catalog": "catalog_search",
    "describe": "describe",
    "ordinary": "invoke",
    "unknown_tool": "invoke",
    "invalid_args": "invoke",
    "forbidden_task": "invoke",
    "invalid_cursor": "tasks_list",
    "unknown_get": "tasks_get",
    "unknown_result": "tasks_result",
    "unknown_cancel": "tasks_cancel",
    "later": "invoke",
}
PMCP_GATE_WRAPPERS = {
    "locked": "tasks_list",
    "wrong_secret": "invoke",
    "still_locked": "tasks_list",
    "authorized": "invoke",
}
PMCP_FRAME_METHODS = {
    "initialize", "server/discover", "tools/list", "tools/call", "tasks/list",
    "tasks/get", "tasks/result", "tasks/cancel",
}
# The outer PMCP tool result reports transport success even when its inner
# wrapper refuses the operation or the backend reports a tool error.
PMCP_WRAPPER_SUCCESSES = frozenset({
    "ordinary", "later", "locked", "still_locked", "wrong_secret", "authorized",
})
PMCP_BACKEND_OUTCOMES = {
    "ordinary": ("tools/call", "list_plugins", None, False),
    "later": ("tools/call", "list_plugins", None, False),
    "locked": ("tasks/list", None, None, None),
    "still_locked": ("tasks/list", None, None, None),
    "wrong_secret": ("tools/call", "handshake", None, True),
    "authorized": ("tools/call", "handshake", None, False),
    "invalid_cursor": ("tasks/list", None, 0, None),
    "unknown_get": ("tasks/get", None, -32602, None),
    "unknown_result": ("tasks/result", None, -32602, None),
}
PMCP_TASK_FLAGS = frozenset({
    "capacity", "retry", "summary_unavailable", "terminal_cancel_refused",
    "invalid_query_required", "handshake_required",
})
PMCP_ENVELOPE_FIELDS = frozenset({"rpc_code", "tool_error", "protocol"})
TOOLS_SELECTORS = (
    "tests/test_mcp_tool_output_matrix.py",
    "tests/test_mcp_packaged_effects.py",
    "tests/smoke/test_mcp_pmcp_consumer.py",
    "tests/test_mcp_protocol_receipts.py",
    "tests/test_mcp2_stdio_wire.py",
    "tests/docs/test_mcpmeta_tool_metadata_contract.py",
    "tests/docs/test_mcpstruct_call_tool_contract.py",
    "tests/test_stdio_tool_descriptions.py",
    "tests/test_tool_schema_handler_parity.py",
    "tests/test_mcpauth_stdio_contract.py",
    "tests/test_mcptasks_reindex.py",
    "tests/test_mcptasks_write_summaries.py",
    "tests/test_issue_145_serve_during_rebuild.py",
    "tests/docs/test_mcpeval_surface_matrix.py",
    "tests/docs/test_mcpeval_evidence_contract.py",
    "tests/docs/test_mcpeval_prompt_pack.py",
)
TASKS_SELECTORS = {
    "installed-tools-matrix": TOOLS_SELECTORS[:2],
    "task-races": (
        "tests/test_mcp_task_registry_settlement.py",
        "tests/test_mcp_task_result_contract.py",
        "tests/test_mcp2_stdio_wire.py",
        "tests/test_mcpauth_stdio_contract.py",
    ),
    "legacy-storage": (
        "tests/test_mcptasks_reindex.py",
        "tests/test_mcptasks_write_summaries.py",
        "tests/test_issue_145_serve_during_rebuild.py",
    ),
    "pmcp-after-tasks": (
        "tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_after_tasks_checkpoint",
    ),
    "task-controls": ("tests/test_mcp_protocol_receipts.py",),
    "task-docs": (
        "tests/docs/test_mcptasks_protocol_contract.py",
        "tests/docs/test_mcpeval_surface_matrix.py",
        "tests/docs/test_mcpeval_evidence_contract.py",
    ),
}
TASKS_UPSTREAM_INPUTS = {
    "before": TOOLS_ORIGINAL_BEFORE_SHA256,
    "after_tools": "94016e550fae267ef82bddd1594cbc3fc3585cfd1f4773ba7eb1947579f0424e",
    "tool_outcomes": "23126e5ebdf06535ec4369a80694f178a873b865b081306f7672234afc7416bf",
    "retrospective": "ab5210f52b17f540b68c703d0a751398c77f0401f3bc02d275a9dafbf07c655e",
}
TASKS_LANDED_TOOLS = "cedd0325c839784b10edde05399e11a408ddf787"
TASKS_QUALIFIED_TOOLS = "9e19389420522720bf0a1a9c342637da6773e601"
TASKS_TOOLS_TREE = "76f720080c234efd02aa7f725f741195a6bf90cd"
TASKS_TOOLS_CASES = "c45e3a0d7ba2c9d6c763b195a983a643458c3f988e8360e4577d1be3a426e9ee"


def tools_matrix_invocation() -> bool:
    """Select the existing TOOLS matrix or the independently bound TASKS replay."""
    phase = os.getenv("MCP_PROTOCOL_PHASE")
    if phase == "CLAIMS":
        if (os.getenv("MCP_CLAIMS_MODE"), os.getenv("MCP_PROTOCOL_PYTEST_INVOCATION")) != (
            "final", "claims-tools",
        ):
            return False
        manifest = Path(os.environ["MCP_CLAIMS_REPORT_MANIFEST"])
        root = Path(os.environ["MCP_CLAIMS_REPORT_ROOT"])
        require(os.environ.get("MCP_PROTOCOL_RUN_MANIFEST") == str(manifest)
                and os.environ.get("MCP_PROTOCOL_EVIDENCE_ROOT") == str(root)
                and tuple(sys.argv[1:]) == PYTEST_OPTIONS + CLAIMS_FINAL_SELECTORS["claims-tools"]
                and load(root / "driver.started") == {
                    "manifest_sha256": digest(manifest), "mode": "final",
                }, "claims_matrix_invocation")
        return True
    return phase == "TOOLS" or (
        phase == "TASKS"
        and os.getenv("MCP_PROTOCOL_CHECKPOINT") == "after-tasks"
        and os.getenv("MCP_PROTOCOL_PYTEST_INVOCATION") == "installed-tools-matrix"
        and bool(os.getenv("MCP_PROTOCOL_RUN_MANIFEST"))
        and not os.getenv("MCP_TOOLS_RUN_MANIFEST")
    )


TOOLS_ANNOTATIONS = {
    "symbol_lookup": (True, False, True, False),
    "search_code": (False, False, False, True),
    "get_status": (False, False, False, True),
    "list_plugins": (True, False, True, False),
    "reindex": (False, True, False, True),
    "write_summaries": (False, True, False, True),
    "summarize_sample": (False, True, False, True),
    "handshake": (False, False, False, False),
}
TOOLS_SUMMARY_REFUSAL_CASES = {
    f"tests/test_mcp_tool_output_matrix.py::test_summary_refusal_counts_request_commits"
    f"[{committed}-{how}-{tool}-{era}]": (era, tool, how, committed)
    for era in (PMCP_PROTOCOL, JULY)
    for tool in ("write_summaries", "summarize_sample")
    for how in ("busy_lock", "rebuild_lock")
    for committed in (0, 1)
}


TOOLS_OWNER_REPLACEMENT_BOUNDARIES = (
    "admission", "publication", "whole_history_fault", "file_history_fault",
    "file_malformed_history", "file_publication",
)
TOOLS_CANCELLED_OWNER_NODES = {
    f"tests/test_mcp_tool_output_matrix.py::test_cancelled_reindex_reports_owner_replacement[{scope}]": scope
    for scope in ("file", "directory")
}


TOOLS_REQUIRED_NODES = frozenset({
    *TOOLS_SUMMARY_REFUSAL_CASES,
    *TOOLS_CANCELLED_OWNER_NODES,
    *(
        f"tests/test_mcp_tool_output_matrix.py::test_reindex_reports_owner_replacement[{boundary}-{era}]"
        for boundary in TOOLS_OWNER_REPLACEMENT_BOUNDARIES
        for era in (PMCP_PROTOCOL, JULY)
    ),
    *(
        f"tests/test_mcp_tool_output_matrix.py::test_known_reindex_task_payload_shapes[{variant}]"
        for variant in ("file", "unchanged", "cancelled_file", "cancelled_directory")
    ),
    "tests/test_mcp_tool_output_matrix.py::test_scoped_reindex_serializes_a_structured_semantic_blocker",
    *(
        f"tests/test_mcp_packaged_effects.py::test_packaged_tool_effects[{era}]"
        for era in (PMCP_PROTOCOL, JULY)
    ),
    "tests/test_mcp2_stdio_wire.py::test_protected_calls_check_auth_before_argument_validation_or_setup",
    "tests/test_mcpauth_stdio_contract.py::test_handshake_gate_precedes_all_lazy_initialization",
    "tests/test_mcp2_stdio_wire.py::test_full_task_slots_return_the_actionable_message_through_call_tool",
    *(
        f"tests/test_mcp2_stdio_wire.py::test_handler_exceptions_stay_tool_error_results[{rpc}-{boundary}]"
        for rpc in ("False", "True")
        for boundary in ("wire", "dispatch")
    ),
    "tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_checkpoint",
    "tests/test_mcp_protocol_receipts.py::test_tools_catalog_rejects_blanket_schema_at_the_observation_predicate",
    *(
        "tests/test_mcp_protocol_receipts.py::test_tools_case_envelope_rejects_contradictory_reply_fields"
        f"[{variant}]"
        for variant in ("success", "tool-error", "text-error", "admission", "rpc-fault", "denial")
    ),
    "tests/test_mcp_protocol_receipts.py::test_tools_full_projection_requires_the_same_admitted_candidate",
    "tests/test_mcp_protocol_receipts.py::test_pmcp_checker_rejects_relabeling_and_missing_observations",
    "tests/test_mcp_protocol_receipts.py::test_tools_pmcp_correlation_requires_independent_ingress_and_egress",
    "tests/test_mcp_protocol_receipts.py::test_tools_witness_inventory_distinguishes_packaged_and_injected_observations",
    *(
        f"tests/test_mcp_tool_output_matrix.py::test_legacy_serialization_preserves_lexical_list_and_status_object[{era}]"
        for era in ("2024-11-05", "2025-03-26")
    ),
    *(
        f"tests/test_mcp_tool_output_matrix.py::test_installed_catalog_and_lexical_outcomes[{era}]"
        for era in ("2024-11-05", "2025-03-26", PMCP_PROTOCOL, JULY)
    ),
    *(
        f"tests/test_mcp_tool_output_matrix.py::{name}[{era}]"
        for name in (
            "test_source_catalog_and_sanitization", "test_source_unknown_name_escape",
            "test_shared_dispatch_outcomes_match_listed_schemas",
            "test_search_serializes_degraded_and_served_stale_metadata",
            "test_status_first_use_and_warm_semantic_leases",
            "test_reindex_serializes_file_failure_safely",
            "test_sample_sanitizes_an_individual_failure_in_a_mixed_result",
            "test_search_timeout_sanitizes_after_service_entry",
            "test_tool_scope_and_sqlite_refusals",
        )
        for era in (PMCP_PROTOCOL, JULY)
    ),
    *(
        f"tests/test_mcp_tool_output_matrix.py::test_injected_summary_overwrite_witness[{era}-{scenario}]"
        for scenario in (
            "batch-read-only", "batch-overwrite", "fallback-overwrite", "explicit-overwrite",
            "queued-search-unchanged",
        )
        for era in (PMCP_PROTOCOL, JULY)
    ),
})


TOOLS_INJECTED_CASES = {
    "batch-read-only": ("summarize_sample", "batch_read_only"),
    "batch-overwrite": ("summarize_sample", "overwrite"),
    "fallback-overwrite": ("summarize_sample", "fallback_overwrite"),
    "explicit-overwrite": ("write_summaries", "overwrite"),
    "queued-search-unchanged": ("search_code", "queued_unchanged"),
}
TOOLS_NODE_WITNESSES = {
    **{
        node: f"tools-reindex-cancelled-owner-{scope}.json"
        for node, scope in TOOLS_CANCELLED_OWNER_NODES.items()
    },
    "tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_checkpoint": "pmcp-after-tools.json",
    "tests/test_mcp_tool_output_matrix.py::test_scoped_reindex_serializes_a_structured_semantic_blocker":
        "tools-injected-reindex-blocker.json",
    **{
        f"tests/test_mcp_tool_output_matrix.py::test_reindex_reports_owner_replacement[{boundary}-{era}]":
            f"tools-reindex-owner-{era}-{boundary}.json"
        for boundary in TOOLS_OWNER_REPLACEMENT_BOUNDARIES
        for era in (PMCP_PROTOCOL, JULY)
    },
    **{
        f"tests/test_mcp_tool_output_matrix.py::test_known_reindex_task_payload_shapes[{variant}]":
            f"tools-reindex-worker-{variant}.json"
        for variant in ("file", "unchanged", "cancelled_file", "cancelled_directory")
    },
    **{
        node: f"tools-writer-refusal-{era}-{tool}-{how}-{committed}.json"
        for node, (era, tool, how, committed) in TOOLS_SUMMARY_REFUSAL_CASES.items()
    },
    **{
        f"tests/test_mcp_tool_output_matrix.py::test_installed_catalog_and_lexical_outcomes[{era}]":
            f"tools-installed-{era}.json"
        for era in ("2024-11-05", "2025-03-26", PMCP_PROTOCOL, JULY)
    },
    **{
        f"tests/test_mcp_packaged_effects.py::test_packaged_tool_effects[{era}]":
            f"tools-effects-{era}.json"
        for era in (PMCP_PROTOCOL, JULY)
    },
    **{
        f"tests/test_mcp_tool_output_matrix.py::test_search_serializes_degraded_and_served_stale_metadata[{era}]":
            f"tools-readiness-{era}.json"
        for era in (PMCP_PROTOCOL, JULY)
    },
    **{
        f"tests/test_mcp_tool_output_matrix.py::test_shared_dispatch_outcomes_match_listed_schemas[{era}]":
            f"tools-shared-dispatch-{era}.json"
        for era in (PMCP_PROTOCOL, JULY)
    },
    **{
        f"tests/test_mcp_tool_output_matrix.py::test_tool_scope_and_sqlite_refusals[{era}]":
            f"tools-scope-refusals-{era}.json"
        for era in (PMCP_PROTOCOL, JULY)
    },
    **{
        f"tests/test_mcp_tool_output_matrix.py::test_source_catalog_and_sanitization[{era}]":
            f"tools-search-refusals-{era}.json"
        for era in (PMCP_PROTOCOL, JULY)
    },
    **{
        f"tests/test_mcp_tool_output_matrix.py::{name}[{era}]": f"tools-{slug}-{era}.json"
        for era in (PMCP_PROTOCOL, JULY)
        for name, slug in (
            ("test_search_timeout_sanitizes_after_service_entry", "search-timeout"),
            ("test_sample_sanitizes_an_individual_failure_in_a_mixed_result", "sample-mixed"),
            ("test_reindex_serializes_file_failure_safely", "reindex-file"),
        )
    },
    **{
        f"tests/test_mcp_tool_output_matrix.py::test_injected_summary_overwrite_witness[{era}-{scenario}]":
            f"tools-injected-{era}-{tool}-{variant}.json"
        for scenario, (tool, variant) in TOOLS_INJECTED_CASES.items()
        for era in (PMCP_PROTOCOL, JULY)
    },
}


def pmcp_configuration_digest() -> str:
    return projection_digest({
        "gateway": "3.0.3", "server": PMCP_SERVER, "transport": "stdio",
        "sessions": ["open", "gated"], "plugin_workers": 2, "plugin_memory_mb": 512,
    })


def pmcp_dependency_digest(launcher: Path, gateway_wheel: Path) -> str:
    python = launcher.with_name("python")
    dependencies = subprocess.check_output(
        ["uv", "pip", "freeze", "--python", str(python)],
        cwd=launcher.parent, stderr=subprocess.DEVNULL, timeout=20,
    )
    lines = dependencies.splitlines(keepends=True)
    gateway = [line for line in lines if re.match(rb"^pmcp[ =@]", line)]
    require(
        gateway == [f"pmcp @ {gateway_wheel.as_uri()}\n".encode()],
        "tools_gateway_distribution",
    )
    require(
        launcher.read_bytes().startswith(b"#!" + os.fsencode(python) + b"\n")
        and b"from pmcp.cli import main\n" in launcher.read_bytes(),
        "tools_gateway_entrypoint",
    )
    site = Path(subprocess.check_output(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        cwd=launcher.parent, stderr=subprocess.DEVNULL, text=True, timeout=20,
    ).strip())
    require(site.is_relative_to(launcher.parent.parent), "tools_gateway_package_origin")
    with zipfile.ZipFile(gateway_wheel) as wheel:
        members = [name for name in wheel.namelist() if name.startswith("pmcp/") and not name.endswith("/")]
        require("pmcp/cli.py" in members, "tools_gateway_package")
        for member in members:
            installed = site / member
            require(
                installed.is_file() and installed.resolve() == installed
                and installed.read_bytes() == wheel.read(member),
                "tools_gateway_package",
            )
    return hashlib.sha256(b"".join(line for line in lines if line not in gateway)).hexdigest()


def verify_tools_output_schema(
    schema: dict, payload: dict, *, malformed: tuple[dict, ...] = ({},),
) -> None:
    """Apply the same schema predicate to observed and malformed tool results."""
    from jsonschema import Draft202012Validator

    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    require(all(not validator.is_valid(value) for value in malformed), "tools_blanket_schema")
    require(validator.is_valid(payload), "tools_output_schema")
    alternatives = schema.get("oneOf", ())
    require(
        sum(Draft202012Validator(branch).is_valid(payload) for branch in alternatives) == 1,
        "tools_schema_alternatives",
    )


def verify_tools_packaged_observation(
    observation: dict, *, sessions: set[str], version: str, entrypoint_sha256: str,
) -> None:
    """Verify serialized schema, request and installed-child evidence."""
    from jsonschema import Draft202012Validator

    verify_tools_projection(observation)
    injections = observation.get("injections", [])
    require(
        observation["evidence_kind"] == "packaged_stdio"
        and (injections == [] or type(injections) is int and injections == 0),
        "tools_packaged_provenance",
    )
    keys(observation["sessions"], sessions, "tools_packaged_sessions")
    pids = set()
    request_ids = {}
    for label, session in observation["sessions"].items():
        keys(session, {
            "identity", "entrypoint_sha256", "injections", "catalog",
            "catalog_order", "annotations", "catalog_frame_sha256",
            "catalog_request_id", "catalog_response_id",
        }, "tools_packaged_session")
        require(
            session["injections"] == [] and session["entrypoint_sha256"] == entrypoint_sha256,
            "tools_packaged_provenance",
        )
        identity = session["identity"]
        _verify_identity(identity, version)
        require(identity["pid"] not in pids, "tools_packaged_boot")
        pids.add(identity["pid"])
        request_ids[label] = {verify_tools_request(
            session["catalog_request_id"], session["catalog_response_id"],
        )}
        keys(session["catalog"], set(CATALOG), "tools_packaged_catalog")
        require(
            session["catalog_order"] == list(CATALOG)
            and is_digest(session["catalog_frame_sha256"]),
            "tools_packaged_catalog",
        )
        keys(session["annotations"], set(CATALOG), "tools_annotations")
        for tool, annotations in session["annotations"].items():
            keys(annotations, {
                "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint",
            }, "tools_annotations")
            require(all(
                annotations[key] is hint
                for key, hint in zip(
                    ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"),
                    TOOLS_ANNOTATIONS[tool], strict=True,
                )
            ), "tools_annotations")
        for schema in session["catalog"].values():
            Draft202012Validator.check_schema(schema)
            require(not Draft202012Validator(schema).is_valid({}), "tools_blanket_schema")
        if observation["schema"].endswith(".v3"):
            require(
                session["catalog_frame_sha256"] == projection_digest({
                    field: session[field] for field in (
                        "catalog", "catalog_order", "annotations",
                        "catalog_request_id", "catalog_response_id",
                    )
                }),
                "tools_catalog_projection_digest",
            )

    for case_id, case in observation["cases"].items():
        require(
            not {"schema", "evidence_kind", "fixture", "exclusion"} & case.keys(),
            "tools_packaged_case_contract",
        )
        require(case["session"] in sessions, "tools_packaged_case_session")
        request_id = verify_tools_request(case["request_id"], case["response_id"])
        seen = request_ids[case["session"]]
        require(request_id not in seen and is_digest(case["frame_sha256"]), "tools_packaged_frame")
        seen.add(request_id)
        parts = case_id.split(".")
        require(len(parts) == 4 and parts[0] == "tools", "tools_packaged_case_id")
        operation = parts[1]
        if "payload" in case:
            require(
                operation in CATALOG
                and type(case["is_error"]) is bool
                and case["text_matches"] is True
                and type(case["payload"]) is dict
                and case["payload"].get("code") in (case["code"], "fixture"),
                "tools_packaged_payload",
            )
            schema = observation["sessions"][case["session"]]["catalog"][operation]
            verify_tools_output_schema(schema, case["payload"])


def verify_tools_request(request_id: Any, response_id: Any) -> int:
    require(
        type(request_id) is int and request_id > 0
        and type(response_id) is int and response_id == request_id,
        "tools_request_correlation",
    )
    return request_id


def verify_tools_projection(receipt: dict) -> None:
    require(
        receipt.get("projection_sha256") == projection_digest({
            key: value for key, value in receipt.items() if key != "projection_sha256"
        }),
        "tools_projection_digest",
    )


def verify_tools_injected_observation(observation: dict) -> None:
    """Check an injected writer with the same schema predicate and storage counts."""
    require(observation["evidence_kind"] == "injected_handler", "tools_injected_provenance")
    verify_tools_request(observation["request_id"], observation["response_id"])
    require(is_digest(observation["frame_sha256"]), "tools_injected_frame")
    verify_tools_output_schema(observation["output_schema"], observation["payload"])


def read_tools_injected_effect(
    root: Path, name: str, variant: str, era: str, listed_schema: dict,
) -> dict:
    """Load a fresh matrix witness using the selector and installed catalog."""
    observation = load(root / f"tools-injected-{era}-{name}-{variant}.json")
    verify_tools_injected_effect(observation, name, variant, era, listed_schema)
    return observation


def verify_tools_injected_effect(
    observation: dict, name: str, variant: str, era: str, listed_schema: dict,
) -> None:
    """Admit only current effects, including for the frozen fallback_overwrite ID."""
    _verify_injected_effect(observation, name, variant, era, listed_schema, historical=False)


def verify_historical_tools_injected_effect(
    observation: dict, name: str, variant: str, era: str, listed_schema: dict,
) -> None:
    """Check the original TOOLS export, whose failed preview batch really wrote."""
    _verify_injected_effect(observation, name, variant, era, listed_schema, historical=True)


_INJECTED_FRAME_FIELDS = {
    "session", "request_id", "response_id", "result_present", "rpc_error_code",
    "structured_present", "is_error", "payload", "code", "text_matches",
}


def _verify_injected_frame(case_id: str, case: dict, request_id: int) -> None:
    """Bind a successful source call to its place in the v2 fixture transcript."""
    verify_tools_case_envelope(case_id, case)
    require(
        _INJECTED_FRAME_FIELDS <= case.keys()
        and case["session"] == "source" and case["code"] is None
        and verify_tools_request(case["request_id"], case["response_id"]) == request_id
        and case.get("frame_sha256") == projection_digest({key: case[key] for key in _INJECTED_FRAME_FIELDS}),
        "tools_injected_frame",
    )


def _verify_injected_effect(
    observation: dict, name: str, variant: str, era: str, listed_schema: dict, *, historical: bool,
) -> None:
    verify_tools_projection(observation)
    version = "v1" if historical else "v2"
    require(
        (name, variant) in TOOLS_INJECTED_CASES.values() and era in (PMCP_PROTOCOL, JULY)
        and observation.get("schema") == f"mcp_protocol_tools_injected_effect.{version}"
        and observation.get("protocol") == era
        and observation.get("case_id") == f"tools.{name}.sync.{variant}",
        "tools_injected_identity",
    )
    require(projection_digest(observation.get("output_schema")) == projection_digest(listed_schema),
            "tools_listed_schema_identity")
    if not historical:
        # Both eras send initialize/discover, tools/list, denial and handshake first.
        _verify_injected_frame(observation["case_id"], observation, 5)
    verify_tools_injected_observation(observation)
    fallback = variant == "fallback_overwrite"
    changed = variant == "overwrite" or (historical and fallback)
    queued = variant == "queued_unchanged"
    payload = observation["payload"]
    require("error" not in payload and "code" not in payload, "tools_injected_success")
    if name == "write_summaries":
        require(
            payload.get("persisted") is True
            and type(payload.get("chunks_summarized")) is int
            and payload["chunks_summarized"] == 1
            and payload.get("semantic_vectors_written") is False,
            "tools_injected_success",
        )
    elif name == "summarize_sample":
        files = payload.get("files", [])
        require(
            payload.get("persisted") is (variant == "overwrite")
            and payload.get("files_processed") == payload.get("total_chunks") == 1
            and len(files) == 1 and len(files[0].get("summaries", [])) == 1
            and files[0].get("summaries_written") == 1 and "error" not in files[0],
            "tools_injected_success",
        )
    else:
        require(len(payload.get("results", [])) == 1, "tools_injected_success")
    calls = {} if queued else {"batch": 1}
    if fallback:
        calls["per_chunk"] = 1
    initial: dict[str, Any] = {
        "obsolete_summary": True, "updated_summary": False, "old_fingerprint": True,
        "mapping_present": True,
    }
    replaced: dict[str, Any] = {**dict.fromkeys(initial, False), "updated_summary": True}
    if not historical:
        initial["point_id"] = 42
        replaced["point_id"] = None
        require(
            type(observation.get("summary_write_attempts")) is int
            and observation["summary_write_attempts"] == int(changed),
            "tools_injected_writes",
        )
        _verify_injected_work(observation, name, variant, sum(calls.values()))
    require(
        observation.get("fixture") == "resolved_sqlite_writer"
        and observation.get("injections") == ["provider", "runner_dependencies"]
        and observation.get("persist_argument") is (variant == "overwrite")
        and observation.get("is_error") is False
        and observation.get("summary_overwritten") is changed
        and observation.get("semantic_mapping_removed") is changed
        and projection_digest(observation.get("provider_requests")) == projection_digest(calls)
        and type(observation.get("enqueued")) is int and observation["enqueued"] == int(queued)
        and observation.get("queue_drained") is queued
        and projection_digest(observation.get("storage_before")) == projection_digest(initial)
        and projection_digest(observation.get("storage_after"))
            == projection_digest(replaced if changed else initial),
        "tools_injected_storage",
    )
    if name == "write_summaries":
        verify_tools_summary_zero_work(observation, listed_schema, historical=historical)


def _injected_work(variant: str, attempts: int) -> dict:
    """One fixture chunk can take two attempts but yield at most one generated summary."""
    reasons = {
        "queued_unchanged": {"search_warmup_disabled": 1},
        "fallback_overwrite": {"batch_failure": 1},
    }
    return {
        "decision_attempts": 0, "decision_targets": 0,
        "generation_calls": attempts, "generation_targets": attempts,
        "generated_targets": int(attempts > 0), "reused_targets": 0, "local_targets": 0,
        "fallback_reasons": reasons.get(variant, {}),
    }


def _verify_injected_write_payload(
    payload: dict, *, written: int, persisted: bool, cancelled: bool,
) -> None:
    """Match the exact one-chunk write or empty replay, including JSON number types."""
    expected = {
        "chunks_summarized": written, "limit": 1, "persisted": persisted,
        "model_used": None if persisted and not written else "fixture",
        "semantic_vectors_written": False, "summary_chunks_attempted": written,
        "summary_missing_chunks": 0,
        **({"cancelled": True} if cancelled else {}),
    }
    require(
        projection_digest({k: v for k, v in payload.items() if k != "summary_work"})
        == projection_digest(expected),
        "tools_injected_write_payload",
    )


def _verify_injected_work(observation: dict, name: str, variant: str, attempts: int) -> None:
    queued = name == "search_code"
    work = _injected_work(variant, attempts)
    settlements = [{
        "chunk_id": "tools-receipt-sample", "metadata_present": True, "returned_summary": False,
    }] if queued else []
    require(
        projection_digest(observation.get("queue_settlements")) == projection_digest(settlements)
        and "queue_work" in observation
        and projection_digest(observation["queue_work"]) == projection_digest(work if queued else None),
        "tools_injected_queue",
    )
    if queued:
        return
    target = observation["payload"]
    if name == "write_summaries":
        _verify_injected_write_payload(target, written=1, persisted=True, cancelled=False)
    else:
        persisted = variant == "overwrite"
        verify_mixed_sample_payload(target, {"persist": persisted})
        require(
            type(target["files_processed"]) is int and type(target["total_chunks"]) is int,
            "tools_injected_targets",
        )
        target = target["files"][0]
        require(
            all(type(target.get(key)) is int for key in (
                "chunk_count", "chunks_attempted", "summaries_written", "authoritative_chunks", "remaining_chunks",
            ))
            and target.get("chunk_count") == target.get("chunks_attempted") == 1
            and target.get("authoritative_chunks") == int(persisted)
            and target.get("remaining_chunks") == len(target["missing_chunk_ids"]) == int(not persisted)
            and target.get("scope_drained") is persisted
            and target["blocked_call_reason"] is None
            and target.get("local_descriptions") == [],
            "tools_injected_targets",
        )
        work["summaries_committed"] = int(persisted)
    require(projection_digest(target.get("summary_work")) == projection_digest(work),
            "tools_injected_work")


TOOLS_SUMMARY_ZERO_WORK_CASES = {
    "tools.write_summaries.sync.zero_work": (True, False),
    "tools.write_summaries.task_result.zero_work": (False, False),
    "tools.write_summaries.task_result.cancelled": (False, True),
}


def verify_tools_summary_zero_work(
    observation: dict, schema: dict, *, historical: bool = False,
) -> list[dict]:
    cases = observation.get("zero_work_cases")
    keys(cases, TOOLS_SUMMARY_ZERO_WORK_CASES.keys(), "tools_injected_zero_work_cases")
    rows = []
    for case_id, (persisted, cancelled) in TOOLS_SUMMARY_ZERO_WORK_CASES.items():
        case = cases[case_id]
        require(type(case) is dict and type(case.get("payload")) is dict, "tools_injected_zero_work")
        payload = case["payload"]
        require(
            payload.get("persisted") is persisted and payload.get("cancelled", False) is cancelled
            and type(payload.get("chunks_summarized")) is int and payload["chunks_summarized"] == 0
            and payload.get("semantic_vectors_written") is False and "error" not in payload and "code" not in payload
            and case.get("is_error") is False and case.get("text_matches") is True
            and case.get("storage_unchanged") is True and type(case.get("provider_requests")) is int
            and case["provider_requests"] == 0,
            "tools_injected_zero_work",
        )
        if not historical:
            _verify_injected_write_payload(payload, written=0, persisted=persisted, cancelled=cancelled)
            require(
                projection_digest(payload.get("summary_work")) == projection_digest(_injected_work("zero_work", 0)),
                "tools_injected_work",
            )
        origin = dict(observation)
        if persisted and not historical:
            keys(case, _INJECTED_FRAME_FIELDS | {"frame_sha256", "storage_unchanged", "provider_requests"},
                 "tools_summary_zero_work_frame")
            _verify_injected_frame(case_id, case, observation["request_id"] + 1)
        elif persisted:
            require(
                case["session"] == "source" and is_digest(case["frame_sha256"])
                and verify_tools_request(case["request_id"], case["response_id"])
                    > observation["request_id"],
                "tools_summary_zero_work_frame",
            )
        else:
            keys(case, {
                "payload", "is_error", "text_matches", "storage_unchanged", "provider_requests",
            }, "tools_summary_zero_work_worker_fields")
            origin.update(fixture="direct_summary_worker", exclusion="shape_only_no_task_retrieval")
        row = tools_case_projection(case_id, origin, case, schema, shape_only=not persisted)
        require(row["schema_branch"] == 8, "tools_summary_zero_work_branch")
        rows.append(row)
    return rows


def verify_tools_reindex_blocker(observation: dict) -> None:
    from jsonschema import Draft202012Validator

    verify_tools_projection(observation)
    verify_tools_injected_observation(observation)
    payload = observation["payload"]
    require(
        observation["schema"] == "mcp_protocol_tools_injected_blocker.v1"
        and observation["case_id"] == "tools.reindex.sync.scoped_semantic_blocker"
        and observation["protocol"] == PMCP_PROTOCOL
        and observation["fixture"] == "nonstaged_resolver_with_semantic_preflight"
        and observation["injections"] == ["nonstaged_resolver", "semantic_preflight"]
        and type(observation["preflight_calls"]) is int and observation["preflight_calls"] == 1
        and observation["semantic_stage"] == "blocked_preflight"
        and payload["semantic_stage"] in {"blocked_preflight", "fixture"}
        and observation["semantic_blocked"] == payload["semantic_blocked"] == 1
        and observation["blocker_code"] == "qdrant_unreachable"
        and observation["is_error"] is False
        and type(payload["semantic_blocker"]) is dict,
        "tools_reindex_blocker",
    )
    validator = Draft202012Validator(observation["output_schema"])
    directory = observation["directory_failure"]
    verify_tools_output_schema(observation["output_schema"], directory["payload"])
    require(
        directory["is_error"] is False and directory["text_matches"] is True
        and directory["payload"]["mode"] == "merge"
        and directory["payload"]["semantic_failed"] == 1
        and directory["payload"]["semantic_error"] == "Semantic indexing failed."
        and verify_tools_request(directory["request_id"], directory["response_id"])
            != observation["request_id"],
        "tools_reindex_directory_failure",
    )
    require(all(
        not validator.is_valid({**payload, "semantic_blocker": invalid})
        for invalid in ("qdrant_unreachable", {}, {
            **payload["semantic_blocker"], "can_write_semantic_vectors": True,
        })
    ), "tools_reindex_blocker_schema")


def tools_schema_branch(schema: dict, payload: dict) -> int:
    """Return the unique alternative selected by a valid tool payload."""
    from jsonschema import Draft202012Validator

    verify_tools_output_schema(schema, payload)
    return next(
        index for index, alternative in enumerate(schema["oneOf"])
        if Draft202012Validator(alternative).is_valid(payload)
    )


_TOOLS_RPC_FAULTS = {
    "tools.unknown_name.sync.unknown": -32602,
    "tools.unknown_method.sync.unknown": -32601,
    "tools.tasks_list.task.unexposed": -32601,
}
TASKS_FORBIDDEN_ROWS = frozenset(
    f"tools.{tool}.sync.forbidden_task"
    for tool in ("symbol_lookup", "search_code", "get_status", "list_plugins", "summarize_sample")
)
_TOOLS_RPC_RESULT = "tools.reindex.task.file_admission"
_TOOLS_DENIAL = "tools.unknown_name.sync.handshake_required"
_TOOLS_ENVELOPE_FIELDS = {"result_present", "structured_present", "rpc_error_code"}
_TOOLS_RPC_ROW_FIELDS = ("result_present", "rpc_error_code", "available_tools")


def verify_mixed_sample_payload(payload: dict, arguments: dict) -> None:
    """Check the sample summary against the persistence requested by its caller."""
    keys(payload, {"files_processed", "total_chunks", "model_used", "persisted", "files"},
         "tools_mixed_sample_fields")
    require(payload["persisted"] is arguments.get("persist", False), "tools_mixed_sample_persist")


def verify_tools_case_envelope(case_id: str, case: dict, *, shape_only: bool = False) -> None:
    """Check the envelope before projecting a wire or direct-worker outcome."""
    fault = _TOOLS_RPC_FAULTS.get(case_id)
    if case_id in TASKS_FORBIDDEN_ROWS and case.get("result_present") is False:
        fault = -32601
    payload_fields = {field for field in ("payload", "denial_payload", "text") if field in case}
    require(
        (case.get("available_tools") == list(CATALOG)
         if case_id == "tools.unknown_name.sync.unknown" else "available_tools" not in case),
        "tools_case_envelope",
    )
    if case_id == _TOOLS_RPC_RESULT or fault is not None:
        require(
            case.get("result_present") is (fault is None)
            and case.get("structured_present") is False
            and "is_error" in case and case["is_error"] is None
            and "rpc_error_code" in case
            and (case["rpc_error_code"] is None if fault is None else
                 type(case["rpc_error_code"]) is int and case["rpc_error_code"] == fault)
            and not payload_fields and "text_matches" not in case,
            "tools_case_envelope",
        )
        return
    if shape_only:
        require(
            not (_TOOLS_ENVELOPE_FIELDS | {"request_id", "response_id", "frame_sha256"}) & case.keys(),
            "tools_case_envelope",
        )
    else:
        require(
            case.get("result_present") is True
            and case.get("structured_present") is ("text" not in case)
            and "rpc_error_code" in case and case["rpc_error_code"] is None,
            "tools_case_envelope",
        )
    if "text" in case:
        require(
            not shape_only and payload_fields == {"text"} and isinstance(case["text"], str)
            and case.get("is_error") is True and "text_matches" not in case,
            "tools_case_envelope",
        )
    else:
        field = "denial_payload" if case_id == _TOOLS_DENIAL else "payload"
        require(
            payload_fields == {field} and type(case[field]) is dict
            and type(case.get("is_error")) is bool
            and case.get("text_matches") is True,
            "tools_case_envelope",
        )
        if case_id == "tools.summarize_sample.sync.sample_mixed":
            # This parity fixture sends paths only, using the default persistence mode.
            verify_mixed_sample_payload(case[field], {})


def tools_case_projection(
    case_id: str, observation: dict, case: dict, schema: dict | None, *,
    omit_legacy_injected_rpc: bool = False, shape_only: bool = False,
) -> dict:
    """Map an admitted observation to one public case and schema branch."""
    require(
        case is observation or not {"schema", "evidence_kind", "fixture", "exclusion"} & case.keys(),
        "tools_case_contract",
    )
    verify_tools_case_envelope(case_id, case, shape_only=shape_only)
    exclusion = None
    if shape_only:
        exclusion = "shape_only_no_task_retrieval"
    elif case_id.startswith("tools.reindex.task_result.cancelled_owner_") and observation["protocol"] == JULY:
        exclusion = "november_task_result_shape_only"
    require(observation.get("exclusion") == exclusion, "tools_case_exclusion")
    payload = case.get("payload")
    branch = tools_schema_branch(schema, payload) if schema is not None and payload is not None else None
    # These injected witnesses formerly kept only a frame hash. Keep their
    # existing parity rows stable now that the envelope is also retained.
    rpc_fields = () if omit_legacy_injected_rpc else _TOOLS_RPC_ROW_FIELDS
    return {
        "case_id": case_id,
        "protocol": observation["protocol"],
        "fixture": observation.get("fixture", "installed_lexical"),
        "evidence_kind": observation["evidence_kind"],
        "schema_branch": branch,
        "is_error": case.get("is_error"),
        "exclusion": observation.get("exclusion"),
        **{field: case[field] for field in rpc_fields if field in case},
        **{field: payload[field] for field in ("persisted", "cancelled", "mutation_performed", "generation_published", "cause")
           if payload is not None and field in payload},
    }


def verify_tools_worker_shapes(observation: dict, variant: str, catalogs: dict) -> list[dict]:
    verify_tools_projection(observation)
    case_id = f"tools.reindex.task_result.{variant}"
    require(
        observation["schema"] == "mcp_protocol_tools_worker_shape.v3"
        and observation["case_id"] == case_id
        and observation["evidence_kind"] == "injected_handler"
        and observation["fixture"] == "direct_reindex_worker"
        and observation["exclusion"] == "shape_only_no_task_retrieval",
        "tools_worker_shape_identity",
    )
    shapes = observation["shapes"]
    keys(shapes, {PMCP_PROTOCOL, JULY}, "tools_worker_shape_eras")
    cancelled = variant.startswith("cancelled_")
    before = observation["storage_before"]
    after = observation["storage_after"]
    if cancelled:
        verify_tools_reindex_failure_effect(before, after, served=True)
    else:
        verify_tools_reindex_publication(before, after)
    rows = []
    for era, case in shapes.items():
        schema = catalogs[era]["reindex"]
        require(case["output_schema"] == schema, "tools_listed_schema_identity")
        payload = case["payload"]
        require(
            case["is_error"] is False and case["text_matches"] is True
            and payload["cancelled"] is cancelled
            and payload["mode"] == ("merge" if variant == "cancelled_directory" else "file")
            and payload["mutation_performed"] is True
            and (payload.get("error") is None if not cancelled else
                 payload["lexical_rows"] is None and payload["durable_files"] is None
                 and payload["cause"] == "partial_index_failure"
                 and payload["generation_published"] is False
                 and payload["merge_note"].endswith(TOOLS_INDEX_KEPT))
            and (cancelled or payload["indexed_files"] == int(variant == "file")),
            "tools_worker_shape",
        )
        if cancelled:
            verify_tools_output_schema(schema, payload, malformed=({}, {**payload, "mutation_performed": False}))
        row = tools_case_projection(
            case_id, {**observation, "protocol": era}, case, schema, shape_only=True,
        )
        require(row["schema_branch"] == (13 if cancelled else 10), "tools_worker_shape_branch")
        rows.append(row)
    return rows


def verify_tools_generation(case: dict) -> None:
    before = case["generation_before_sha256"]
    after = case["generation_after_sha256"]
    require(
        case["generation_replaced"] is True and is_digest(before) and is_digest(after)
        and before != after and case["payload"]["mutation_performed"] is True,
        "tools_storage_generation",
    )


def verify_tools_writer_refusal_witness(
    observation: dict, era: str, tool: str, how: str, committed: int,
) -> None:
    verify_tools_projection(observation)
    payload = observation["payload"]
    verify_tools_output_schema(observation["output_schema"], payload)
    verify_tools_request(observation["request_id"], observation["response_id"])
    code = "writer_busy" if how == "busy_lock" else "rebuild_in_progress"
    require(
        observation["schema"] == "mcp_protocol_tools_writer_refusal.v1"
        and observation["fixture"] == "sqlite_with_competing_writer"
        and observation["evidence_kind"] == "injected_handler"
        and observation["protocol"] == era and observation["tool"] == payload["tool"] == tool
        and observation["session"] == "source" and observation["text_matches"] is True
        and is_digest(observation["frame_sha256"])
        and observation["code"] == payload["code"] == code
        and observation["is_error"] is True and payload["retryable"] is True
        and payload["mutation_performed"] is bool(committed)
        and type(observation["committed"]) is type(payload["summaries_committed"]) is int
        and observation["committed"] == payload["summaries_committed"] == committed
        and type(observation["provider_calls"]) is int
        and observation["provider_calls"] == committed + 1,
        "tools_writer_refusal_witness",
    )


def verify_tools_shared_dispatch_witness(observation: dict, era: str) -> None:
    verify_tools_projection(observation)
    require(
        observation["schema"] in {
            "mcp_protocol_tools_shared_dispatch.v2", "mcp_protocol_tools_shared_dispatch.v3",
        }
        and observation["fixture"] == "sdk_stdio_common_producers"
        and observation["evidence_kind"] == "injected_handler"
        and observation["protocol"] == era and observation["tools"] == list(CATALOG),
        "tools_shared_dispatch_identity",
    )
    schemas = observation["schemas"]
    keys(schemas, set(CATALOG), "tools_shared_dispatch_schemas")
    expected = {
        (tool, variant): error for tool in CATALOG if tool != "handshake"
        for variant, error in (
            ("handshake_required", "fixture"),
            ("initialization_error", "MCP server initialization failed"),
            ("dispatch_error", f"Tool execution failed: {tool}"),
            ("empty_response", "No response generated"),
        )
    }
    expected.update({
        ("list_plugins", "availability_failure"): "Tool execution failed: list_plugins",
        ("handshake", "wrong_secret"): "fixture",
        ("handshake", "unconfigured"): "fixture",
        ("handshake", "authorized"): None,
    })
    text_cases = {(tool, "sdk_dispatch_error"): "Tool execution failed" for tool in CATALOG}
    for tool, field in {"handshake": "secret", "symbol_lookup": "symbol", "search_code": "query"}.items():
        text_cases[tool, "missing_argument"] = f"Input validation error: {field!r} is a required property"
    for tool, field in {
        "handshake": "secret", "symbol_lookup": "symbol", "search_code": "query",
        "reindex": "path", "write_summaries": "repository", "summarize_sample": "paths",
    }.items():
        text_cases[tool, "invalid_argument"] = f"Input validation error: {field} failed the type rule"
    for tool in ("get_status", "list_plugins"):
        text_cases[tool, "invalid_argument"] = "Input validation error: arguments failed the additionalProperties rule"
    text_cases["search_code", "invalid_source_type"] = "Input validation error: source_type failed the enum rule"
    if era == PMCP_PROTOCOL:
        for tool in ("symbol_lookup", "search_code", "get_status", "list_plugins", "summarize_sample"):
            text_cases[tool, "forbidden_task"] = "This tool does not support task-augmented invocation"
    cases = observation["cases"]
    keys(cases, {f"tools.{tool}.sync.{variant}" for tool, variant in expected.keys() | text_cases.keys()},
         "tools_shared_dispatch_cases")
    seen = set()
    for (tool, variant), error in expected.items():
        case = cases[f"tools.{tool}.sync.{variant}"]
        payload = case["payload"]
        verify_tools_output_schema(schemas[tool], payload)
        request_id = verify_tools_request(case["request_id"], case["response_id"])
        session = "unconfigured" if variant == "unconfigured" else "source"
        require(
            case["session"] == session and (session, request_id) not in seen
            and is_digest(case["frame_sha256"]) and case["text_matches"] is True
            and case["is_error"] is (error is not None)
            and payload.get("error") == error
            and (variant != "handshake_required" or payload.get("code") == "handshake_required")
            and (variant not in {"dispatch_error", "empty_response", "availability_failure"}
                 or payload.get("tool") == tool)
            and (variant != "authorized" or payload.get("authenticated") is True),
            "tools_shared_dispatch_outcome",
        )
        seen.add((session, request_id))
    for (tool, variant), message in text_cases.items():
        case_id = f"tools.{tool}.sync.{variant}"
        case = cases[case_id]
        if variant == "forbidden_task" and observation["schema"].endswith(".v3"):
            keys(case, {"session", "request_id", "response_id", "frame_sha256", "is_error",
                        "structured_present", "result_present", "rpc_error_code"})
            verify_tools_case_envelope(case_id, case)
            request_id = verify_tools_request(case["request_id"], case["response_id"])
            require(
                case["session"] == "source" and ("source", request_id) not in seen
                and is_digest(case["frame_sha256"]) and case["rpc_error_code"] == -32601,
                "tasks_forbidden_wire",
            )
            seen.add(("source", request_id))
            continue
        keys(case, {"session", "request_id", "response_id", "frame_sha256", "is_error",
                    "structured_present", "text", "result_present", "rpc_error_code"},
             "tools_shared_dispatch_text_fields")
        request_id = verify_tools_request(case["request_id"], case["response_id"])
        require(
            case["session"] == "source" and ("source", request_id) not in seen
            and is_digest(case["frame_sha256"]) and case["is_error"] is True
            and case["result_present"] is True and case["rpc_error_code"] is None
            and case["structured_present"] is False and case["text"] == message,
            "tools_shared_dispatch_text_outcome",
        )
        seen.add(("source", request_id))


def tools_generation_files(state: dict) -> set[str]:
    """Validate passive registry and disk observations before comparing them."""
    keys(state, {
        "reason", "readiness", "queryable", "selected_generation_sha256",
        "selected_file_sha256", "generation_files_sha256",
    }, "tools_reindex_storage_fields")
    files = state["generation_files_sha256"]
    require(
        is_digest(state["selected_generation_sha256"])
        and is_digest(state["selected_file_sha256"])
        and type(files) is list and all(is_digest(value) for value in files)
        and files == sorted(set(files)) and state["selected_file_sha256"] in files,
        "tools_reindex_disk_identity",
    )
    return set(files)


TOOLS_INDEX_KEPT = "The previous index was not changed and stays in service."
TOOLS_REINDEX_HINT = (
    "If `mcp-index repository status` shows an error, fix its cause first. Then call `reindex` "
    "with `repository` and without `path`, or run `mcp-index repository sync` in the repository."
)


def verify_tools_reindex_failure_effect(
    before: dict, after: dict, *, served: bool, replaced_files: frozenset[str] = frozenset(),
) -> frozenset[str]:
    """A failed call leaves the index as it found it: ``served`` before and after, or neither.

    The failure is on record in both cases. An index that is not served before
    carries an earlier failure.
    """
    readiness = "ready" if served else "missing_provenance"
    previous = tools_generation_files(before)
    current = tools_generation_files(after)
    require(
        before["reason"] == (None if served else "partial_index_failure")
        and before["readiness"] == after["readiness"] == readiness
        and before["queryable"] is after["queryable"] is served
        and after["reason"] == "partial_index_failure"
        and before["selected_generation_sha256"] == after["selected_generation_sha256"]
        and before["selected_file_sha256"] == after["selected_file_sha256"]
        and len(current - previous) == 1 and previous - current == replaced_files,
        "tools_reindex_failed_effects",
    )
    return frozenset(current - previous)


def verify_tools_reindex_publication(before: dict, after: dict) -> None:
    previous = tools_generation_files(before)
    current = tools_generation_files(after)
    require(
        after["reason"] is None and after["readiness"] == "ready" and after["queryable"] is True
        and before["selected_generation_sha256"] != after["selected_generation_sha256"]
        and after["selected_file_sha256"] in current - previous,
        "tools_reindex_publication_effects",
    )


def verify_tools_reindex_file_outcomes(observation: dict, era: str) -> None:
    verify_tools_projection(observation)
    require(
        observation["schema"] == "mcp_protocol_tools_reindex_file.v4"
        and observation["fixture"] == "sdk_stdio_file_mutation"
        and observation["evidence_kind"] == "injected_handler"
        and observation["protocol"] == era
        and observation["entered"] == [
            "file_unchanged", "stage_created", "stage_created", "file_failed", "directory_failed",
        ],
        "tools_reindex_file_identity",
    )
    variants = {
        "file_unchanged": (10, False, True),
        "staged_stale_source": (12, True, False),
        "staged_ready_failed": (11, True, True),
        "scoped_recovery_refused": (8, True, False),
        "staged_failed": (11, True, True),
        "staged_recovered": (7, False, True),
        "file_failed": (11, True, True),
        "staged_recovered_after_file": (7, False, True),
        "directory_failed": (11, True, True),
    }
    case_ids = {f"tools.reindex.sync.{variant}" for variant in variants}
    cases = observation["cases"]
    storage = observation["storage"]
    keys(cases, case_ids, "tools_reindex_file_cases")
    keys(storage, case_ids, "tools_reindex_storage_cases")
    schema = observation["output_schema"]
    request_ids = set()
    previous_after = None
    failed_files = frozenset()
    for variant, (branch, is_error, mutation) in variants.items():
        case_id = f"tools.reindex.sync.{variant}"
        case = cases[case_id]
        payload = case["payload"]
        request_id = verify_tools_request(case["request_id"], case["response_id"])
        require(
            request_id not in request_ids and case["session"] == "source"
            and is_digest(case["frame_sha256"]) and case["text_matches"] is True
            and case["is_error"] is is_error and payload["mutation_performed"] is mutation
            and tools_case_projection(case_id, observation, case, schema)["schema_branch"] == branch,
            "tools_reindex_file_frame",
        )
        request_ids.add(request_id)
        before = storage[case_id]["before"]
        after = storage[case_id]["after"]
        if previous_after is not None:
            # The dirty-source control deliberately changes readiness around
            # its call, independently of the registry and database identities.
            fields = ("reason", "selected_generation_sha256", "selected_file_sha256", "generation_files_sha256")
            require(all(previous_after[key] == before[key] for key in fields), "tools_reindex_storage_sequence")
        previous_after = after
        if branch == 11:
            verify_tools_output_schema(schema, payload, malformed=({}, {**payload, "mutation_performed": False}))
            # The fixture replaces the index file before ``staged_failed``.
            served = variant != "staged_failed"
            require(
                case["code"] == payload.get("code") == "reindex_failed"
                and payload["error"] == "Reindex failed"
                and payload["details"].endswith(TOOLS_INDEX_KEPT) is served
                and payload["cause"] == "partial_index_failure"
                and payload["generation_published"] is False
                and payload["hint"] == TOOLS_REINDEX_HINT,
                "tools_reindex_failed_outcome",
            )
            failed_files = verify_tools_reindex_failure_effect(
                before, after, served=served, replaced_files=failed_files,
            )
        elif variant == "staged_stale_source":
            tools_generation_files(before)
            require(
                case["code"] == "stale_commit" and before == after
                and before["readiness"] == "stale_commit" and before["queryable"] is False
                and "generation_published" not in payload and "cause" not in payload,
                "tools_reindex_preadmission_effects",
            )
        elif variant == "scoped_recovery_refused":
            tools_generation_files(before)
            require(
                case["code"] == "full_rebuild_required" and before == after
                and before["reason"] == "partial_index_failure"
                and before["readiness"] == "missing_provenance" and before["queryable"] is False,
                "tools_reindex_scoped_recovery_refusal",
            )
        else:
            verify_tools_reindex_publication(before, after)
            if variant == "file_unchanged":
                require(payload["indexed_files"] == 0, "tools_reindex_unchanged_files")


def verify_tools_reindex_owner_replacement(observation: dict, era: str, boundary: str) -> None:
    verify_tools_projection(observation)
    retained = boundary != "admission"
    history_fault = boundary.endswith("_fault")
    malformed_history = boundary.endswith("_malformed_history")
    history_recorded = retained and not (history_fault or malformed_history)
    case = observation["case"]
    case_id = f"tools.reindex.sync.owner_replaced_before_{boundary}"
    verify_tools_case_envelope(case_id, case)
    payload = case["payload"]
    verify_tools_request(case["request_id"], case["response_id"])
    require(
        observation["schema"] == "mcp_protocol_tools_reindex_owner_replacement.v1"
        and observation["fixture"] == "sdk_stdio_owner_replacement"
        and observation["evidence_kind"] == "injected_handler"
        and observation["protocol"] == era and observation["boundary"] == boundary
        and observation["replacement_preserved"] is True
        and observation["malformed_history_preserved"] is malformed_history
        and type(observation["history_read_faults"]) is int
        and observation["history_read_faults"] == (2 if history_fault else 0)
        and type(observation["databases_added"]) is int
        and observation["databases_added"] == int(retained)
        and type(observation["failed_entries_added"]) is int
        and observation["failed_entries_added"] == int(history_recorded)
        and case["session"] == "source" and is_digest(case["frame_sha256"])
        and case["text_matches"] is True and case["is_error"] is True
        and case["code"] == payload["code"] == "reindex_failed"
        and payload["mutation_performed"] is retained
        and tools_case_projection(case_id, observation, case, observation["output_schema"])
        ["schema_branch"] == (14 if retained else 12),
        "tools_reindex_owner_replacement",
    )
    if retained:
        require(
            payload["cause"] == "repository_owner_changed"
            and payload["generation_published"] is False
            and payload["registry_failure_recorded"] is False
            and payload["failed_database_retained"] is True
            and payload["failed_history_recorded"] is history_recorded,
            "tools_reindex_owner_retained_effects",
        )


def verify_tools_cancelled_owner_replacement(
    observation: dict, scope: str, catalogs: dict,
) -> list[dict]:
    verify_tools_projection(observation)
    require(
        observation["schema"] == "mcp_protocol_tools_cancelled_owner_replacement.v1"
        and observation["fixture"] == "sdk_stdio_cancelled_owner_replacement"
        and observation["evidence_kind"] == "injected_handler"
        and observation["scope"] == scope and scope in ("file", "directory")
        and observation["status"] == "cancelled"
        and observation["status_message"] in {
            "Reindex cancelled without publishing a generation.",
            "Cancellation requested; waiting for a safe stop point.",
        }
        and observation["replacement_preserved"] is True
        and type(observation["databases_added"]) is int and observation["databases_added"] == 1
        and type(observation["retained_file_rows"]) is int and observation["retained_file_rows"] > 0
        and type(observation["failed_entries_added"]) is int and observation["failed_entries_added"] == 1,
        "tools_cancelled_owner_storage",
    )
    shapes = observation["shapes"]
    keys(shapes, {PMCP_PROTOCOL, JULY}, "tools_cancelled_owner_eras")
    require(shapes[PMCP_PROTOCOL]["case"] == shapes[JULY]["case"], "tools_cancelled_owner_frame")
    rows = []
    for era, shape in shapes.items():
        schema = catalogs[era]["reindex"]
        require(shape["output_schema"] == schema, "tools_listed_schema_identity")
        case = shape["case"]
        case_id = f"tools.reindex.task_result.cancelled_owner_{scope}"
        verify_tools_case_envelope(case_id, case)
        payload = case["payload"]
        verify_tools_request(case["request_id"], case["response_id"])
        require(
            case["is_error"] is False and case["text_matches"] is True
            and case["session"] == "source" and is_digest(case["frame_sha256"])
            and payload["mode"] == ("file" if scope == "file" else "merge")
            and payload["merge_note"] == "Reindex cancelled without publishing a generation."
            and payload["cancelled"] is True and payload["mutation_performed"] is True
            and payload["cause"] == "repository_owner_changed"
            and payload["generation_published"] is False
            and payload["registry_failure_recorded"] is False
            and payload["failed_database_retained"] is True
            and payload["failed_history_recorded"] is True,
            "tools_cancelled_owner_effect",
        )
        row = tools_case_projection(
            case_id,
            {**observation, "protocol": era, "exclusion": (
                "november_task_result_shape_only" if era == JULY else None
            )},
            case, schema,
        )
        require(row["schema_branch"] == 13, "tools_cancelled_owner_branch")
        rows.append(row)
    return rows


def verify_tools_nested_failure(observation: dict, era: str, slug: str) -> dict:
    """Return the single checked wire case under its required parity ID."""
    verify_tools_projection(observation)
    tool, fixture, branch = {
        "search-timeout": ("search_code", "sdk_stdio_search_timeout", 5),
        "sample-mixed": ("summarize_sample", "sdk_stdio_sample_mixed", 9),
    }[slug]
    search = slug == "search-timeout"
    expected_counts = {"service": 1, "settled": 1} if search else {"batch": 2, "read_failures": 3}
    require(
        observation["schema"] == "mcp_protocol_tools_nested_failure.v1"
        and observation["fixture"] == fixture and observation["protocol"] == era
        and observation["evidence_kind"] == "injected_handler"
        and observation["entry_counts"] == expected_counts
        and all(type(value) is int for value in observation["entry_counts"].values()),
        "tools_nested_failure_identity",
    )
    case_id = f"tools.{tool}.sync.{slug.replace('-', '_')}"
    case = observation.get("case")
    require(type(case) is dict, "tools_nested_failure_case")
    verify_tools_case_envelope(case_id, case)
    payload = case["payload"]
    verify_tools_output_schema(observation["output_schema"], payload)
    require(
        verify_tools_request(case["request_id"], case["response_id"]) == 3
        and case["session"] == "source"
        and case["frame_sha256"] == projection_digest({
            key: value for key, value in case.items() if key != "frame_sha256"
        })
        and case["text_matches"] is True and case["is_error"] is search,
        "tools_nested_failure_frame",
    )
    if search:
        require(payload.get("error") == "Search timeout" and bool(payload.get("details")),
                "tools_nested_failure_timeout")
    else:
        outcomes = [row.get("error") for row in payload["files"]]
        require(
            len(outcomes) == 5 and outcomes.count("Could not summarize file") == 1
            and outcomes.count("Could not read file") == 3 and outcomes.count(None) == 1,
            "tools_nested_failure_sample_outcomes",
        )
    require(tools_schema_branch(observation["output_schema"], payload) == branch,
            "tools_nested_failure_branch")
    checked = {case_id: case}
    if "cases" in observation:
        keys(observation["cases"], {case_id}, "tools_nested_failure_cases")
        require(projection_digest(observation["cases"]) == projection_digest(checked),
                "tools_nested_failure_cases")
    return checked


def verify_tools_search_refusals(observation: dict, era: str) -> None:
    verify_tools_projection(observation)
    require(
        observation["schema"] == "mcp_protocol_tools_search_refusals.v1"
        and observation["fixture"] == "sdk_stdio_search_service"
        and observation["evidence_kind"] == "injected_handler"
        and observation["protocol"] == era
        and type(observation["service_failures_entered"]) is int
        and observation["service_failures_entered"] == 1,
        "tools_search_refusals_identity",
    )
    expected = {
        "service_failure": ("error", "Search failed"),
        "invalid_friction_category": ("error", "Invalid friction categories"),
        "whitespace_query": ("error", "Invalid query"),
        "empty_query": ("error", "Missing parameter"),
        "invalid_limit": ("error", "Invalid search source filters"),
        "semantic_not_ready": ("code", "semantic_not_ready"),
        "semantic_search_failed": ("code", "semantic_search_failed"),
    }
    cases = observation["cases"]
    keys(cases, {f"tools.search_code.sync.{variant}" for variant in expected}, "tools_search_refusals_cases")
    seen = set()
    for variant, (field, value) in expected.items():
        case = cases[f"tools.search_code.sync.{variant}"]
        payload = case["payload"]
        verify_tools_output_schema(observation["output_schema"], payload)
        request_id = verify_tools_request(case["request_id"], case["response_id"])
        require(
            case["session"] == "source" and request_id not in seen
            and is_digest(case["frame_sha256"]) and case["text_matches"] is True
            and case["is_error"] is True and payload.get(field) == value
            and case["code"] == payload.get("code")
            and (bool(payload.get("details")) if field == "error" else payload.get("results") == []),
            "tools_search_refusals_outcome",
        )
        seen.add(request_id)


def verify_tools_scope_refusals(observation: dict, era: str) -> None:
    verify_tools_projection(observation)
    tools = {"symbol_lookup", "search_code", "reindex", "write_summaries", "summarize_sample"}
    require(
        observation["schema"] == "mcp_protocol_tools_scope_refusals.v1"
        and observation["fixture"] == "sdk_stdio_scoped_repositories"
        and observation["evidence_kind"] == "injected_handler"
        and observation["protocol"] == era,
        "tools_scope_refusals_identity",
    )
    schemas = observation["schemas"]
    keys(schemas, tools, "tools_scope_refusals_schemas")
    expected = {
        **{(tool, "outside_allowed_roots"): ("code", "path_outside_allowed_roots") for tool in tools},
        **{(tool, "generation_unavailable"): ("code", "index_unavailable") for tool in tools},
        **{(tool, "unregistered_repository"): ("readiness", "unregistered_repository")
           for tool in ("reindex", "write_summaries", "summarize_sample")},
        **{(tool, "conflicting_scope"): ("code", "conflicting_path_and_repository")
           for tool in ("reindex", "summarize_sample")},
        **{(tool, "missing_sqlite"): ("error", "sqlite_store not initialized")
           for tool in ("write_summaries", "summarize_sample")},
        **{(tool, "backend_unavailable"): ("error", "Summarization not available")
           for tool in ("write_summaries", "summarize_sample")},
        ("reindex", "missing_path"): ("error", "Path not found"),
        ("reindex", "outside_selected_repository"): ("code", "path_outside_selected_repository"),
        ("symbol_lookup", "unknown_repository"): ("safe_fallback", "native_search"),
        ("symbol_lookup", "empty_symbol"): ("error", "Missing parameter"),
        ("summarize_sample", "conflicting_paths"): ("code", "conflicting_path_and_repository"),
    }
    cases = observation["cases"]
    keys(cases, {f"tools.{tool}.sync.{variant}" for tool, variant in expected}, "tools_scope_refusals_cases")
    seen = set()
    for (tool, variant), (field, value) in expected.items():
        case = cases[f"tools.{tool}.sync.{variant}"]
        payload = case["payload"]
        verify_tools_output_schema(schemas[tool], payload)
        request_id = verify_tools_request(case["request_id"], case["response_id"])
        if field == "readiness":
            require(
                case["code"] == value and payload.get("results") == []
                and payload["readiness"]["ready"] is False
                and payload["mutation_performed" if tool == "reindex" else "persisted"] is False,
                "tools_scope_readiness_refusal",
            )
        else:
            require(payload.get(field) == value and case["code"] == payload.get("code"), "tools_scope_refusals_value")
        require(
            case["session"] == "source" and request_id not in seen
            and is_digest(case["frame_sha256"]) and case["text_matches"] is True
            and case["is_error"] is True
            and (variant != "unknown_repository" or case["code"] == "index_unavailable")
            and (variant != "generation_unavailable" or payload.get("safe_fallback") == "native_search")
            and (variant != "outside_selected_repository" or payload.get("mutation_performed") is False),
            "tools_scope_refusals_outcome",
        )
        seen.add(request_id)


def verify_tools_readiness_witness(observation: dict, era: str) -> None:
    verify_tools_projection(observation)
    require(
        observation["schema"] == "mcp_protocol_tools_readiness.v1"
        and observation["fixture"] == "seeded_sqlite_live_rebuild"
        and observation["evidence_kind"] == "injected_handler"
        and observation["protocol"] == era,
        "tools_readiness_witness_identity",
    )
    schemas = observation["schemas"]
    keys(schemas, {"search_code", "symbol_lookup"}, "tools_readiness_schemas")
    cases = observation["cases"]
    expected = {
        "tools.search_code.sync.degraded", "tools.search_code.sync.unavailable",
        "tools.search_code.sync.served_stale", "tools.symbol_lookup.sync.definition",
        "tools.symbol_lookup.sync.degraded_miss", "tools.symbol_lookup.sync.served_stale",
    }
    keys(cases, expected, "tools_readiness_cases")
    request_ids = set()
    indexed = observation["previous_commit_sha256"]
    target = observation["target_commit_sha256"]
    require(is_digest(indexed) and is_digest(target) and indexed != target, "tools_readiness_commits")
    for case_id, case in cases.items():
        _, tool, _, variant = case_id.split(".")
        verify_tools_output_schema(schemas[tool], case["payload"])
        request_id = verify_tools_request(case["request_id"], case["response_id"])
        require(
            request_id not in request_ids and is_digest(case["frame_sha256"])
            and case["text_matches"] is True and case["is_error"] is (variant == "unavailable"),
            "tools_readiness_frame",
        )
        request_ids.add(request_id)
        if variant in {"unavailable", "served_stale"}:
            require(
                case["last_indexed_commit_sha256"] == indexed and case["current_commit_sha256"] == target,
                "tools_readiness_commits",
            )
        if variant == "served_stale":
            require(
                case["rebuild_target_sha256"] == target
                and case["payload"]["readiness"]["rebuild"]["in_progress"] is True,
                "tools_readiness_stale",
            )
    require(
        all(cases[f"tools.search_code.sync.{v}"]["payload"]["results"] for v in ("degraded", "served_stale"))
        and cases["tools.search_code.sync.unavailable"]["payload"]["safe_fallback"] == "native_search"
        and cases["tools.symbol_lookup.sync.degraded_miss"]["payload"]["result"] == "not_found",
        "tools_readiness_outcomes",
    )
    degraded = cases["tools.search_code.sync.degraded"]["payload"].get("coverage")
    hit = cases["tools.search_code.sync.degraded"].get("fixture_file_hits")
    symbol_coverage = cases["tools.symbol_lookup.sync.degraded_miss"]["payload"].get("coverage")
    require(
        type(degraded) is dict and degraded == symbol_coverage
        and degraded.get("state") == "degraded"
        and type(hit) is int
        and 0 < hit <= len(cases["tools.search_code.sync.degraded"]["payload"]["results"])
        and type(degraded.get("deferred_files")) is int and degraded["deferred_files"] > 0
        and bool(degraded.get("missing_grammars")) and bool(degraded.get("unavailable_languages"))
        and type(degraded.get("recoverable")) is bool and bool(degraded.get("remediation")),
        "tools_readiness_degraded_coverage",
    )


TOOLS_INSTALLED_SUMMARY_REFUSALS = {
    "tools.write_summaries.sync.refused",
    "tools.summarize_sample.sync.read_refused",
    "tools.summarize_sample.sync.write_refused",
}


def verify_tools_installed_summary_refusal(case_id: str, case: dict, schema: dict) -> None:
    tool = case_id.split(".")[1]
    expected_branch = {"write_summaries": 6, "summarize_sample": 7}[tool]
    require(
        case["payload"].get("error") == "Summarization not available"
        and case["code"] is None and "code" not in case["payload"]
        and case["is_error"] is True
        and case["result_present"] is True and case["structured_present"] is True
        and case["rpc_error_code"] is None and case["text_matches"] is True
        and tools_schema_branch(schema, case["payload"]) == expected_branch,
        "tools_installed_summary_refusal",
    )


def verify_tools_installed_cases(cases: dict, catalog: dict) -> None:
    structured = {
        ("get_status", "cold"): False,
        ("handshake", "authorized"): False,
        **{(tool, "ready"): False for tool in ("get_status", "search_code", "symbol_lookup", "list_plugins")},
        ("write_summaries", "refused"): True,
        ("handshake", "refused"): True,
        ("summarize_sample", "read_refused"): True,
        ("summarize_sample", "write_refused"): True,
        ("reindex", "file"): False,
        ("reindex", "staged_full"): False,
    }
    names = {f"tools.{tool}.sync.{variant}": error for (tool, variant), error in structured.items()}
    codes = {"tools.unknown_name.sync.unknown": -32602, "tools.unknown_method.sync.unknown": -32601}
    denial = "tools.unknown_name.sync.handshake_required"
    reindex_denial = "tools.reindex.sync.packaged_handshake_required"
    keys(cases, {*names, *codes, denial, reindex_denial}, "tools_installed_cases")
    for case_id, expected_error in names.items():
        case = cases[case_id]
        require(
            type(case["payload"]) is dict and case["is_error"] is expected_error
            and case["session"] == ("cold" if case_id == "tools.get_status.sync.cold" else "ready"),
            "tools_installed_case",
        )
    for case_id in TOOLS_INSTALLED_SUMMARY_REFUSALS:
        verify_tools_installed_summary_refusal(case_id, cases[case_id], catalog[case_id.split(".")[1]])
    for case_id, code in codes.items():
        verify_tools_case_envelope(case_id, cases[case_id])
        require(
            cases[case_id]["session"] == "ready" and cases[case_id]["rpc_error_code"] == code
        and "payload" not in cases[case_id]
        and cases[case_id].get("result_present") is False,
            "tools_installed_rpc",
        )
    require(
        cases["tools.unknown_name.sync.unknown"].get("available_tools") == list(CATALOG),
        "tools_installed_rpc_names",
    )
    require(
        cases[denial]["session"] == "ready" and cases[denial]["is_error"] is True
        and cases[denial]["code"] == cases[denial]["denial_payload"].get("code") == "handshake_required",
        "tools_installed_auth",
    )
    verify_tools_case_envelope(denial, cases[denial])
    require(
        cases[denial]["frame_sha256"] == projection_digest({
            key: value for key, value in cases[denial].items() if key != "frame_sha256"
        }),
        "tools_installed_auth_frame",
    )
    authorization_payload = cases[denial]["denial_payload"]
    keys(authorization_payload, {"error", "code"}, "tools_installed_auth_fields")
    verify_tools_output_schema(catalog["reindex"], authorization_payload)
    reindex = cases[reindex_denial]
    require(
        reindex["session"] == "ready" and reindex["is_error"] is True
        and reindex["code"] == "handshake_required"
        and reindex["payload"] == authorization_payload
        and tools_schema_branch(catalog["reindex"], reindex["payload"]) == 0,
        "tools_installed_auth",
    )
    require(
        cases["tools.handshake.sync.authorized"]["payload"]["authenticated"] is True
        and cases["tools.search_code.sync.ready"]["payload"]["results"]
        and type(cases["tools.list_plugins.sync.ready"]["availability_rows"]) is int
        and cases["tools.list_plugins.sync.ready"]["availability_rows"] > 0,
        "tools_installed_ready",
    )
    # These are the last two calls in the installed lexical fixture's ready
    # session. The request numbers are fixture sequence numbers, not child PIDs.
    frame_fields = {
        "session", "request_id", "response_id", "result_present", "rpc_error_code",
        "structured_present", "is_error", "payload", "code", "text_matches",
    }
    for mode, request_id, branch in (("file", 16, 10), ("staged_full", 17, 7)):
        case_id = f"tools.reindex.sync.{mode}"
        case = cases[case_id]
        verify_tools_case_envelope(case_id, case)
        payload = case["payload"]
        require(
            verify_tools_request(case["request_id"], case["response_id"]) == request_id
            and payload.get("mode") == mode
            and case["code"] is None and payload.get("code") is None
            and payload["mutation_performed"] is True
            and tools_schema_branch(catalog["reindex"], payload) == branch,
            "tools_installed_reindex_outcome",
        )
        require(
            case["frame_sha256"] == projection_digest({field: case[field] for field in frame_fields}),
            "tools_installed_reindex_frame",
        )
    staged = cases["tools.reindex.sync.staged_full"]
    verify_tools_generation(staged)
    before = {
        "old_symbol_present": True, "replacement_symbol_present": False,
        "obsolete_summary_present": True, "semantic_mapping_present": True,
    }
    require(
        staged["storage_before"] == before
        and staged["storage_after"] == {key: not value for key, value in before.items()},
        "tools_installed_storage",
    )


def verify_tools_configured_cases(observation: dict, era: str) -> None:
    from jsonschema import Draft202012Validator

    cases = observation["cases"]
    cold = {
        "tools.get_status.sync.configured_cold": None,
        "tools.symbol_lookup.sync.missing_index": "index_unavailable",
        "tools.search_code.sync.missing_index": "index_unavailable",
        "tools.write_summaries.sync.missing_index": "missing_index",
        "tools.summarize_sample.sync.missing_index": "missing_index",
        "tools.reindex.sync.missing_index": "full_rebuild_required",
    }
    ready = {
        "tools.get_status.sync.configured_ready": None,
        "tools.get_status.sync.configured_warm": None,
        "tools.search_code.sync.ready_empty": None,
        "tools.search_code.sync.lexical_effects": None,
        "tools.search_code.sync.semantic_effects": None,
        "tools.search_code.sync.provider_refused": "semantic_search_failed",
        "tools.search_code.sync.vectors_unlinked": "semantic_not_ready",
        "tools.search_code.sync.configured_warmup_refusal": None,
        "tools.write_summaries.sync.configured_writer_refusal": None,
        "tools.summarize_sample.sync.configured_read_refusal": None,
        "tools.summarize_sample.sync.configured_write_refusal": None,
        "tools.reindex.sync.delete_source": None,
        "tools.reindex.sync.amend_source": None,
        "tools.reindex.sync.scoped_merge": None,
    }
    isolated = {
        "tools.write_summaries.sync.configured_writer_refusal",
        "tools.summarize_sample.sync.configured_read_refusal",
        "tools.summarize_sample.sync.configured_write_refusal",
    }
    initial = "tools.reindex.sync.initial_embedding"
    create = "tools.reindex.task.file_admission"
    task_refusal = "tools.reindex.task.whole_repository_refusal"
    unexposed = "tools.tasks_list.task.unexposed"
    if era == JULY:
        extra = {unexposed}
    else:
        extra = {create}
        ready[task_refusal] = "task_scope_unsupported"
        writer_task = "tools.write_summaries.task.configured_writer_refusal"
        ready[writer_task] = None
        isolated.add(writer_task)
    keys(cases, {*cold, *ready, *extra, initial}, "tools_configured_cases")
    for session, outcomes in (("cold", cold), ("ready", ready), ("builder", {initial: None})):
        for case_id, code in outcomes.items():
            case = cases[case_id]
            require(
                case["session"] == session and type(case["payload"]) is dict
                and case["code"] == code
                and case["is_error"] is (code is not None or case_id in isolated),
                "tools_configured_outcome",
            )
            counts = case["provider_and_qdrant_requests"]
            require(
                type(counts) is dict
                and set(counts) <= {
                    "index_embedding", "query_embedding", "qdrant", "qdrant_ingress", "batch_summary", "models",
                }
                and all(type(count) is int and count > 0 for count in counts.values())
                and counts.get("qdrant_ingress", 0) >= counts.get("qdrant", 0),
                "tools_effect_counters",
            )
    if era == JULY:
        require(cases[unexposed]["rpc_error_code"] == -32601, "tools_configured_task")
    else:
        task = cases[create]
        require(
            task["admitted"] is True
            and type(task["active_semantic_points"]) is int and task["active_semantic_points"] > 0
            and task["generation_before_sha256"] == cases["tools.reindex.sync.scoped_merge"][
                "generation_after_sha256"
            ]
            and is_digest(task["generation_after_sha256"])
            and task["published_commit_unchanged"] is True
            and is_digest(task["active_point_values_sha256"])
            and is_digest(task["active_collections_sha256"])
            and type(task["provider_and_qdrant_requests_after_admission"]) is dict
            and all(type(count) is int and count > 0
                    for count in task["provider_and_qdrant_requests_after_admission"].values()),
            "tools_configured_task",
        )
    require(
        cases["tools.get_status.sync.configured_cold"]["readiness"] == "missing_index"
        and cases["tools.get_status.sync.configured_cold"]["semantic_active"] is False
        and type(cases["tools.get_status.sync.configured_cold"]["storage_entries_created"]) is int
        and cases["tools.get_status.sync.configured_cold"]["storage_entries_created"] == 0
        and cases["tools.get_status.sync.configured_ready"]["readiness"] == "ready"
        and cases["tools.get_status.sync.configured_ready"]["semantic_ready"] is True,
        "tools_configured_readiness",
    )
    first_status = cases["tools.get_status.sync.configured_ready"]
    warm_status = cases["tools.get_status.sync.configured_warm"]
    ready_ids = sorted(case["request_id"] for case in cases.values() if case["session"] == "ready")
    require(
        [first_status["request_id"], warm_status["request_id"]] == ready_ids[:2]
        and warm_status["readiness"] == "ready" and warm_status["semantic_ready"] is True,
        "tools_configured_first_status",
    )
    empty = cases["tools.search_code.sync.ready_empty"]
    require(
        empty["payload"].get("results") == []
        and empty["payload"].get("include_source_metadata") is True
        and bool(empty["payload"].get("query"))
        and empty["query_matches"] is True
        and empty["readiness_state"] == "ready"
        and empty["payload"]["readiness"]["ready"] is True
        and empty["commits_match"] is True,
        "tools_configured_ready_empty",
    )
    unavailable = cases["tools.search_code.sync.missing_index"]
    require(
        unavailable["readiness_state"] == "missing_index" and unavailable["query_matches"] is True
        and unavailable["remediation_matches"] is True
        and unavailable["payload"]["readiness"]["ready"] is False
        and unavailable["payload"]["safe_fallback"] == "native_search",
        "tools_configured_unavailable",
    )
    for case_id, keys_required in (
        (initial, {"index_embedding", "qdrant"}),
        ("tools.get_status.sync.configured_ready", {"qdrant"}),
        ("tools.search_code.sync.semantic_effects", {"query_embedding", "qdrant"}),
        ("tools.search_code.sync.provider_refused", {"query_embedding"}),
    ):
        require(keys_required <= cases[case_id]["provider_and_qdrant_requests"].keys(), "tools_observed_effect")
    for case_id in {
        *cold, "tools.get_status.sync.configured_warm",
        "tools.search_code.sync.lexical_effects", "tools.search_code.sync.ready_empty",
        "tools.search_code.sync.vectors_unlinked",
    }:
        require(cases[case_id]["provider_and_qdrant_requests"] == {}, "tools_unexpected_effect")
    for case_id in isolated | {"tools.search_code.sync.configured_warmup_refusal"}:
        case = cases[case_id]
        storage = case["storage_before"]
        keys(storage, {"obsolete_summaries", "semantic_links", "qdrant_points"}, "tools_configured_storage")
        require(
            case["provider_and_qdrant_requests"] == {}
            and case["derived_state_unchanged"] is True
            and all(type(count) is int and count > 0 for count in storage.values())
            and case["storage_after"] == storage,
            "tools_configured_storage",
        )
    for case_id in isolated:
        name = case_id.split(".")[1]
        verify_tools_installed_summary_refusal(
            case_id, cases[case_id], observation["sessions"]["ready"]["catalog"][name],
        )
    schema = observation["sessions"]["ready"]["catalog"]["search_code"]
    validator = Draft202012Validator(schema)
    for variant in ("lexical_effects", "semantic_effects"):
        hit_case = cases[f"tools.search_code.sync.{variant}"]
        require(
            hit_case["payload"].get("results") and type(hit_case["fixture_file_hits"]) is int
            and 0 < hit_case["fixture_file_hits"] <= len(hit_case["payload"]["results"]),
            "tools_configured_search_hit",
        )
    semantic_case = cases["tools.search_code.sync.semantic_effects"]
    semantic = semantic_case["payload"]
    require(
        semantic_case["query_matches"] is True
        and semantic_case["semantic_fallback_status"] == semantic["semantic_fallback_status"] == "not_attempted"
        and is_digest(semantic_case["collection_sha256"])
        and semantic_case["profile_sha256"] == projection_digest("tools-effects")
        and semantic.get("semantic_requested") is True
        and semantic.get("semantic_source") == "semantic"
        and bool(semantic.get("semantic_profile_id"))
        and bool(semantic.get("semantic_collection_name"))
        and all(
            hit.get("semantic_source") == "semantic"
            and hit.get("semantic_profile_id") == semantic["semantic_profile_id"]
            and hit.get("semantic_collection_name") == semantic["semantic_collection_name"]
            for hit in semantic["results"]
        ),
        "tools_configured_semantic_hit_metadata",
    )
    for variant, status, crossed in (
        ("provider_refused", "failed_runtime", "refused_not_ready"),
        ("vectors_unlinked", "refused_not_ready", "failed_runtime"),
    ):
        payload = cases[f"tools.search_code.sync.{variant}"]["payload"]
        require(
            payload["semantic_fallback_status"] == status and payload["results"] == []
            and ("remediation" in payload) is (variant == "vectors_unlinked")
            and not validator.is_valid({**payload, "semantic_fallback_status": crossed}),
            "tools_semantic_refusal_status",
        )
    deleted = cases["tools.reindex.sync.delete_source"]
    amended = cases["tools.reindex.sync.amend_source"]
    scoped = cases["tools.reindex.sync.scoped_merge"]
    verify_tools_generation(deleted)
    verify_tools_generation(amended)
    verify_tools_generation(scoped)
    source_points = deleted["removed_source_points_from_active_generation"]
    require(
        all(type(value) is int and value > 0 for value in (source_points, deleted["removed_summaries"]))
        and deleted["retained_old_generation_points"] == source_points
        and deleted["generation_after_sha256"] == amended["generation_before_sha256"]
        and amended["generation_after_sha256"] == scoped["generation_before_sha256"],
        "tools_replacement_generation_storage",
    )
    require(
        type(amended["replacement_points"]) is int and amended["replacement_points"] > 0
        and all(
            is_digest(amended[f"original_{field}_sha256"])
            and is_digest(amended[f"amended_{field}_sha256"])
            and amended[f"original_{field}_sha256"] != amended[f"amended_{field}_sha256"]
            for field in ("collections", "derivatives")
        )
        and is_digest(scoped["collections_sha256"])
        and scoped["collections_reused"] is (
            scoped["collections_sha256"] == amended["amended_collections_sha256"]
        )
        and scoped["same_commit"] is True
        and scoped["same_commit_point_membership"] is True
        and all(is_digest(scoped[f"{label}_point_values_sha256"]) for label in ("amended", "merged")),
        "tools_amended_source_points",
    )


def verify_tools_packaged_controls(
    observation: dict, injected: dict, *, version: str, entrypoint_sha256: str,
) -> None:
    """Run authentic-input mutations through the production witness predicates."""
    from copy import deepcopy

    options = {
        "sessions": {"cold", "ready"},
        "version": version,
        "entrypoint_sha256": entrypoint_sha256,
    }
    verify_tools_packaged_observation(observation, **options)
    verify_tools_injected_observation(injected)

    blanket = deepcopy(observation)
    blanket["sessions"]["ready"]["catalog"]["search_code"] = {"type": "object"}
    relabeled = {**injected, "evidence_kind": "packaged_stdio"}
    for mutation, rejection in (
        (blanket, "tools_blanket_schema"),
        (relabeled, "tools_packaged_provenance"),
    ):
        mutation.pop("projection_sha256")
        mutation["projection_sha256"] = projection_digest(mutation)
        try:
            verify_tools_packaged_observation(mutation, **options)
        except ReceiptError as exc:
            require(str(exc) == rejection, "tools_control_rejection")
        else:
            raise ReceiptError("tools_control_accepted")


def verify_tools_installed_refusal_controls(observation: dict, *, version: str, entrypoint_sha256: str) -> None:
    """The installed authorization branch cannot substitute for a backend refusal."""
    from copy import deepcopy

    options = {"sessions": {"cold", "ready"}, "version": version, "entrypoint_sha256": entrypoint_sha256}
    catalog = observation["sessions"]["ready"]["catalog"]
    verify_tools_packaged_observation(observation, **options)
    verify_tools_installed_cases(observation["cases"], catalog)
    denial = observation["cases"]["tools.unknown_name.sync.handshake_required"]
    for case_id in TOOLS_INSTALLED_SUMMARY_REFUSALS:
        mutation = deepcopy(observation)
        case = mutation["cases"][case_id]
        case.update(payload=denial["denial_payload"], code=denial["code"])
        case["frame_sha256"] = projection_digest({
            key: value for key, value in case.items() if key != "frame_sha256"
        })
        mutation["projection_sha256"] = projection_digest({
            key: value for key, value in mutation.items() if key != "projection_sha256"
        })
        verify_tools_packaged_observation(mutation, **options)
        try:
            verify_tools_installed_cases(mutation["cases"], catalog)
        except ReceiptError as exc:
            require(str(exc) == "tools_installed_summary_refusal", "tools_control_rejection")
        else:
            raise ReceiptError("tools_control_accepted")


def verify_pmcp_envelope(envelope: Any) -> None:
    keys(envelope, PMCP_ENVELOPE_FIELDS, "pmcp_envelope")
    require(
        (envelope["rpc_code"] is None or type(envelope["rpc_code"]) is int)
        and (envelope["tool_error"] is None or type(envelope["tool_error"]) is bool)
        and envelope["protocol"] in (None, PMCP_PROTOCOL, JULY)
        and (envelope["rpc_code"] is None or envelope["tool_error"] is None),
        "pmcp_envelope",
    )


def verify_pmcp_task_shape(shape: Any) -> None:
    keys(shape, PMCP_TASK_FLAGS | {"task_status"}, "pmcp_task_shape")
    require(
        shape["task_status"] in (None, "working", "completed", "failed", "cancelled")
        and all(type(shape[key]) is bool for key in PMCP_TASK_FLAGS),
        "pmcp_task_shape",
    )


def verify_pmcp_correlation(record: dict, *, tasks_phase: bool = False) -> None:
    cases = record["cases"]
    require(record["installed_startup_verified"] is True, "pmcp_backend_startup")
    keys(record["correlation"], set(cases), "pmcp_correlation_cases")
    gateway_requests = set()
    backend_requests = set()
    for case_id, proof in record["correlation"].items():
        fields = {"gateway_request", "disposition", "gateway", "usable_result", "events"}
        if tasks_phase:
            fields.update({"client_task_sha256", "client_reindex_failed"})
        if tasks_phase and case_id == "safe_fault_result":
            fields.add("gateway_safe_message")
        keys(
            proof, fields | ({"worker_checkpoint_witnessed"} if case_id == "race_cancel" else set()),
            "pmcp_correlation_case",
        )
        gateway_id = proof["gateway_request"]
        require(
            type(gateway_id) is int and gateway_id > 2 and gateway_id not in gateway_requests,
            "pmcp_gateway_request",
        )
        gateway_requests.add(gateway_id)
        verify_pmcp_task_shape(proof["gateway"])
        if tasks_phase:
            task = proof["client_task_sha256"]
            require((task is None or is_digest(task))
                    and type(proof["client_reindex_failed"]) is bool, "tasks_pmcp_client_identity")
        require(type(proof["usable_result"]) is bool, "pmcp_gateway_outcome")
        if case_id in {"ordinary", "later"}:
            require(proof["usable_result"] is True, "pmcp_gateway_outcome")
        if case_id in {"wrong_secret", "authorized"}:
            require(
                proof["gateway"]["handshake_required"] is (case_id == "wrong_secret"),
                "pmcp_gateway_auth",
            )
        events = proof["events"]
        backend = cases[case_id]["backend"]
        require(type(events) is list and type(backend) is list, "pmcp_correlation_events")
        require(
            proof["disposition"] == ("forwarded" if backend else "local"),
            "pmcp_disposition",
        )
        directions = [event["event"] for event in events]
        expected = [
            direction for _ in backend for direction in ("ingress", "egress")
        ]
        if case_id == "race_cancel":
            require(proof["worker_checkpoint_witnessed"] is True, "pmcp_race_barrier")
            expected = ["ingress", "completion_barrier", "egress"]
        require(directions == expected, "pmcp_ingress_egress")
        ingress = [event for event in events if event["event"] == "ingress"]
        egress = [event for event in events if event["event"] == "egress"]
        for sent, received, frame in zip(ingress, egress, backend, strict=True):
            ingress_fields = {"event", "request", "method", "tool", "task_mode", "task_origin", "barrier"}
            egress_fields = {"event", "request", "task_status"} | PMCP_ENVELOPE_FIELDS | PMCP_TASK_FLAGS
            if tasks_phase:
                ingress_fields.add("task_sha256")
                egress_fields.update({"task_sha256", "related_task_sha256",
                                      "text_only_result", "result_present", "reindex_failed"})
            keys(sent, ingress_fields, "pmcp_ingress")
            if tasks_phase and case_id == "safe_fault_result" and received["rpc_code"] is not None:
                egress_fields.add("safe_fault_sha256")
            keys(received, egress_fields, "pmcp_egress")
            if tasks_phase:
                require(all(value is None or is_digest(value) for value in (
                    sent["task_sha256"], received["task_sha256"], received["related_task_sha256"],
                )) and type(received["text_only_result"]) is bool
                    and type(received["reindex_failed"]) is bool
                    and (not received["reindex_failed"] or received["tool_error"] is True)
                    and received["result_present"] is (received["rpc_code"] is None)
                    and (received["result_present"] or (
                        received["task_sha256"] is None and received["related_task_sha256"] is None
                        and not received["text_only_result"]
                    )), "tasks_pmcp_backend_identity")
            request = sent["request"]
            require(
                type(request) is int and request > 0 and request not in backend_requests
                and type(received["request"]) is int and received["request"] == request
                and sent["method"] == frame["method"] and sent["tool"] == frame["tool"]
                and all(received[key] == frame[key] for key in PMCP_ENVELOPE_FIELDS)
                and type(sent["task_mode"]) is bool
                and sent["barrier"] is (case_id == "race_cancel")
                and (sent["task_origin"] is None or type(sent["task_origin"]) is int),
                "pmcp_correlated_backend",
            )
            backend_requests.add(request)
            verify_pmcp_task_shape({
                key: received[key] for key in PMCP_TASK_FLAGS | {"task_status"}
            })
        if case_id == "race_cancel":
            sent, completed, received = events
            keys(completed, {"event", "task_origin"}, "pmcp_race_barrier")
            require(
                sent["method"] == "tasks/cancel"
                and type(sent["task_origin"]) is int
                and completed["task_origin"] == sent["task_origin"]
                and received["terminal_cancel_refused"] is True,
                "pmcp_race_barrier",
            )


def verify_pmcp_checkpoint(
    path: Path, expected: dict[str, Any], checkpoint: str, *, require_ingress: bool = False,
) -> dict[str, Any]:
    """Validate a PMCP projection against separately admitted runtime identities."""
    identity = {
        "source_revision", "lock_sha256", "wheel_sha256", "gateway_wheel_sha256",
        "gateway_entrypoint_sha256", "config_sha256",
    }
    dependency_field = "gateway_dependencies_sha256"
    if require_ingress:
        identity.add(dependency_field)
    keys(expected, identity, "pmcp_identity")
    for key, value in expected.items():
        require(is_digest(value, 40 if key == "source_revision" else 64), "pmcp_identity")
    require(expected["config_sha256"] == pmcp_configuration_digest(), "pmcp_configuration")
    receipt = load(path)
    keys(receipt, identity | {
        "schema", "checkpoint", "gateway_version", "nonce", "owner", "elapsed_ns",
        "sessions", "projection_sha256",
    }, "pmcp_receipt")
    body = {key: value for key, value in receipt.items() if key != "projection_sha256"}
    require(receipt["projection_sha256"] == projection_digest(body), "pmcp_projection_digest")
    require(
        checkpoint in ("before", "after-tools")
        and receipt["schema"] == (
            "mcp_protocol_pmcp.v2" if require_ingress else "mcp_protocol_pmcp.v1"
        )
        and receipt["checkpoint"] == checkpoint
        and receipt["gateway_version"] == "3.0.3"
        and is_digest(receipt["nonce"], 32)
        and type(receipt["owner"]) is int and receipt["owner"] >= 0
        and type(receipt["elapsed_ns"]) is int and receipt["elapsed_ns"] > 0
        and all(receipt[key] == expected[key] for key in identity),
        "pmcp_identity",
    )
    keys(receipt["sessions"], {"open", "gated"}, "pmcp_sessions")
    for session, record in receipt["sessions"].items():
        fields = {
            "gateway_protocol", "backend_protocol", "cases",
            "direct_unknown_tool", "direct_unknown_method",
        }
        if require_ingress:
            fields |= {"correlation", "installed_startup_verified"}
        keys(record, fields, "pmcp_session")
        require(
            record["gateway_protocol"] == record["backend_protocol"] == PMCP_PROTOCOL,
            "pmcp_protocol",
        )
        unknown_tool = record["direct_unknown_tool"]
        unknown_method = record["direct_unknown_method"]
        verify_pmcp_envelope(unknown_tool)
        verify_pmcp_envelope(unknown_method)
        require(
            unknown_tool == {
                "rpc_code": None if checkpoint == "before" else -32602,
                "tool_error": True if checkpoint == "before" else None,
                "protocol": None,
            }
            and unknown_method == {"rpc_code": -32601, "tool_error": None, "protocol": None},
            "pmcp_direct_fallback",
        )
        cases = record["cases"]
        scenarios = dict(PMCP_CASE_WRAPPERS)
        if session == "gated":
            scenarios.update(PMCP_GATE_WRAPPERS)
        keys(cases, set(scenarios), "pmcp_cases")
        for case_id, wrapper in scenarios.items():
            case = cases[case_id]
            keys(case, {"wrapper", "ok", "envelope", "backend"}, "pmcp_case")
            require(
                case["wrapper"] == f"gateway.{wrapper}" and type(case["ok"]) is bool,
                "pmcp_case",
            )
            verify_pmcp_envelope(case["envelope"])
            require(isinstance(case["backend"], list), "pmcp_frames")
            for frame in case["backend"]:
                keys(frame, {"method", "tool", "rpc_code", "tool_error", "protocol"}, "pmcp_frame")
                require(
                    frame["method"] in PMCP_FRAME_METHODS
                    and frame["tool"] in (None, *CATALOG, "tools_receipt_missing"),
                    "pmcp_frame",
                )
                verify_pmcp_envelope({
                    key: frame[key] for key in ("rpc_code", "tool_error", "protocol")
                })
            require(
                case["ok"] == (case_id in PMCP_WRAPPER_SUCCESSES)
                and case["envelope"] == {
                    "rpc_code": None, "tool_error": False, "protocol": None,
                },
                "pmcp_wrapper_outcome",
            )
            outcome = PMCP_BACKEND_OUTCOMES.get(case_id)
            backend = [] if outcome is None else [{
                **dict(zip(("method", "tool", "rpc_code", "tool_error"), outcome, strict=True)),
                "protocol": None,
            }]
            require(case["backend"] == backend, "pmcp_backend_outcome")
        if require_ingress:
            verify_pmcp_correlation(record)
    return receipt


def verify_pmcp_supplement_pair(
    before_path: Path, after_path: Path, expected: dict, *, collector_revision: str,
) -> dict:
    """Compare retrospective task controls against the independently pinned old-wheel run."""
    require(digest(private(before_path)) == TOOLS_RETROSPECTIVE_BASELINE_SHA256, "pmcp_supplement_baseline")
    before, after = load(before_path), load(after_path)
    for receipt in (before, after):
        keys(receipt, {
            "schema", "checkpoint", "kind", "nonce", "owner", "observed_at",
            "source_revision", "lock_sha256", "wheel_sha256", "gateway_wheel_sha256",
            "gateway_entrypoint_sha256", "gateway_dependencies_sha256", "gateway_config_sha256",
            "fixture_sha256", "original_before_sha256", "collector_revision", "elapsed_ns",
            "sessions", "projection_sha256",
        }, "pmcp_supplement")
        verify_tools_projection(receipt)
        require(
            receipt["schema"] == "mcp_protocol_pmcp_supplement.v1"
            and receipt["original_before_sha256"] == TOOLS_ORIGINAL_BEFORE_SHA256
            and is_digest(receipt["nonce"], 32)
            and type(receipt["owner"]) is int and receipt["owner"] >= 0
            and type(receipt["elapsed_ns"]) is int and receipt["elapsed_ns"] > 0,
            "pmcp_supplement_identity",
        )
    identity = {
        "source_revision", "lock_sha256", "wheel_sha256", "gateway_wheel_sha256",
        "gateway_entrypoint_sha256", "gateway_dependencies_sha256",
    }
    require(
        before["checkpoint"] == "before"
        and before["kind"] == "retrospective_baseline_wheel_replay"
        and after["checkpoint"] == "after-tools" and after["kind"] == "candidate_replay"
        and before["nonce"] != after["nonce"]
        and before["wheel_sha256"] != after["wheel_sha256"]
        and before["source_revision"] != after["source_revision"]
        and after["collector_revision"] == collector_revision
        and all(after[key] == expected[key] for key in identity),
        "pmcp_supplement_identity",
    )
    start = datetime.fromisoformat(before["observed_at"])
    end = datetime.fromisoformat(after["observed_at"])
    require(
        datetime(2026, 12, 2, 20, 22, 37, tzinfo=timezone.utc) < start < end,
        "pmcp_supplement_chronology",
    )
    for key in ("gateway_wheel_sha256", "gateway_dependencies_sha256", "gateway_config_sha256", "fixture_sha256"):
        require(is_digest(after[key]) and before[key] == after[key], "pmcp_supplement_fixture")
    for receipt in (before, after):
        keys(receipt["sessions"], {
            "gated_capacity", "open_capacity", "gated_lifecycle", "open_lifecycle",
        }, "pmcp_supplement_sessions")
    for label, reference in before["sessions"].items():
        candidate = after["sessions"][label]
        for record in (reference, candidate):
            verify_pmcp_correlation(record)
        require(
            reference["cases"] == candidate["cases"]
            and reference["correlation"] == candidate["correlation"]
            and reference["backend_protocol"] == candidate["backend_protocol"] == PMCP_PROTOCOL
            and reference["gateway_protocol"] == candidate["gateway_protocol"] == PMCP_PROTOCOL
            and reference["direct_unknown_method"] == candidate["direct_unknown_method"]
            == {"rpc_code": -32601, "tool_error": None, "protocol": None},
            "pmcp_supplement_outcome_drift",
        )
        require(
            reference["direct_unknown_tool"] == {"rpc_code": None, "tool_error": True, "protocol": None}
            and candidate["direct_unknown_tool"] == {"rpc_code": -32602, "tool_error": None, "protocol": None},
            "pmcp_supplement_direct_unknown",
        )
        if label.endswith("_capacity"):
            verify_pmcp_capacity(candidate)
        else:
            verify_pmcp_lifecycle(candidate)
            eras = {"2024-11-05", "2025-03-26", PMCP_PROTOCOL, JULY}
            keys(reference["direct_eras"], eras, "pmcp_supplement_direct_eras")
            keys(candidate["direct_eras"], eras, "pmcp_supplement_direct_eras")
            for era, baseline in reference["direct_eras"].items():
                observed = candidate["direct_eras"][era]
                gated = label.startswith("gated_")
                invalid = {
                    **dict.fromkeys(PMCP_TASK_FLAGS, False), "task_status": None,
                    "rpc_code": None, "tool_error": True, "protocol": None,
                    "invalid_query_required": True,
                }
                require(
                    baseline == {
                        "invalid_args_before_handshake": invalid, "invalid_args": invalid,
                        "tasks_list_before_handshake": {
                            "rpc_code": -32601 if era == JULY else None,
                            "tool_error": None, "protocol": None,
                        },
                    }
                    and observed == {
                        **baseline,
                        "invalid_args_before_handshake": {
                            **invalid,
                            "invalid_query_required": not gated,
                            "handshake_required": gated,
                        },
                    },
                    "pmcp_supplement_invalid_args",
                )
    return {
        "schema": "mcp_protocol_pmcp_supplement_comparison.v1",
        "baseline_sha256": TOOLS_RETROSPECTIVE_BASELINE_SHA256,
        "candidate_sha256": digest(after_path),
        "candidate_wheel_sha256": after["wheel_sha256"],
        "candidate_source_revision": after["source_revision"],
        "scope": "retrospective_task_controls",
    }


def verify_pmcp_capacity(session: dict) -> None:
    cases = session["cases"]
    proof = session["correlation"]
    fills = {f"fill_{n:03}_start" for n in range(256)}
    require({key for key in cases if key.startswith("fill_")} == fills, "pmcp_capacity_count")
    for case in fills:
        sent, received = proof[case]["events"]
        require(
            cases[case]["ok"] is True and sent["tool"] == "reindex" and sent["task_mode"] is True
            and received["task_status"] == "working",
            "pmcp_capacity_admission",
        )
    sent, received = proof["capacity"]["events"]
    gateway = proof["capacity"]["gateway"]
    require(
        cases["capacity"]["ok"] is True and sent["tool"] == "reindex" and sent["task_mode"] is True
        and received["rpc_code"] is None and received["tool_error"] is True
        and received["capacity"] is True and received["retry"] is True and received["task_status"] is None
        and gateway["capacity"] is True and gateway["retry"] is True and gateway["task_status"] is None,
        "pmcp_capacity_retry",
    )
    for case in ("capacity_first_working", "capacity_last_working"):
        require(proof[case]["gateway"]["task_status"] == "working", "pmcp_capacity_working")
    verify_pmcp_summary_refusal(proof["summary_at_capacity"])


def verify_pmcp_summary_refusal(case: dict) -> None:
    sent, received = case["events"]
    require(
        sent["tool"] == "write_summaries" and sent["task_mode"] is True
        and received["summary_unavailable"] is True and received["capacity"] is False
        and received["tool_error"] is True and received["task_status"] is None,
        "pmcp_summary_before_admission",
    )


def verify_pmcp_lifecycle(session: dict) -> None:
    proof = session["correlation"]
    for label, expected in (("normal", "completed"), ("failed", "failed"), ("active", "cancelled"), ("race", "completed")):
        require(
            proof[f"{label}_terminal"]["gateway"]["task_status"] == expected
            and any(event.get("method") == "tasks/result" for event in proof[f"{label}_result"]["events"]),
            "pmcp_task_terminal_outcome",
        )
    require(
        proof["terminal_cancel"]["disposition"] == "local"
        and proof["active_cancel"]["disposition"] == "forwarded"
        and session["cases"]["race_cancel"]["ok"] is False
        and proof["race_cancel"]["events"][-1]["rpc_code"] == 0
        and proof["race_cancel"]["gateway"]["terminal_cancel_refused"] is True
        and proof["race_result"]["usable_result"] is True,
        "pmcp_task_cancellation",
    )
    verify_pmcp_summary_refusal(proof["summary_task_refusal"])


def admit_tools_run(manifest_path: Path, root: Path) -> tuple[dict, dict, dict]:
    """Admit the original checkpoint and the retained candidate independently."""
    private(root, directory=True)
    require(manifest_path.parent == root, "manifest_location")
    run = load(manifest_path)
    keys(run, {
        "schema", "candidate_wire_manifest", "candidate_wire_sha256",
        "before_receipt", "before_sha256", "before_identity",
        "gateway_executable", "gateway_wheel", "gateway_wheel_sha256",
    }, "tools_run")
    require(run["schema"] == "mcp_protocol_tools_run.v1", "tools_run")
    before_path = Path(run["before_receipt"])
    require(
        run["before_sha256"] == TOOLS_ORIGINAL_BEFORE_SHA256
        and digest(private(before_path)) == run["before_sha256"],
        "tools_before_digest",
    )
    before = verify_pmcp_checkpoint(before_path, run["before_identity"], "before")
    wire_manifest = Path(run["candidate_wire_manifest"])
    require(
        is_digest(run["candidate_wire_sha256"])
        and digest(private(wire_manifest.parent / "wire.json")) == run["candidate_wire_sha256"],
        "tools_candidate_wire_digest",
    )
    candidate = preflight(wire_manifest, wire_manifest.parent)
    verify_external_root(root, Path(candidate["source_checkout"]), Path(__file__).resolve().parents[1])
    require(
        not root.is_relative_to(Path(candidate["install_root"])),
        "tools_install_evidence_root",
    )
    verify_wire(wire_manifest.parent, candidate)
    require(
        candidate["source_revision"] != before["source_revision"]
        and candidate["wheel_sha256"] != before["wheel_sha256"],
        "tools_candidate_identity",
    )
    launcher = Path(run["gateway_executable"])
    require(
        str(launcher) == os.environ.get("MCP_TOOLS_PMCP")
        and launcher.is_absolute() and launcher.resolve() == launcher
        and launcher.is_file() and os.access(launcher, os.X_OK),
        "tools_gateway_entrypoint",
    )
    expected = {
        key: candidate[key] for key in ("source_revision", "lock_sha256", "wheel_sha256")
    }
    expected.update({
        "gateway_wheel_sha256": run["gateway_wheel_sha256"],
        "gateway_entrypoint_sha256": digest(launcher),
        "config_sha256": pmcp_configuration_digest(),
    })
    gateway_wheel = private(Path(run["gateway_wheel"]))
    require(
        digest(gateway_wheel) == expected["gateway_wheel_sha256"]
        == before["gateway_wheel_sha256"] == os.environ.get("MCP_TOOLS_PMCP_WHEEL_SHA256"),
        "tools_gateway_wheel",
    )
    expected["gateway_dependencies_sha256"] = pmcp_dependency_digest(launcher, gateway_wheel)
    require(
        expected["gateway_dependencies_sha256"] == TOOLS_ORIGINAL_GATEWAY_DEPENDENCIES_SHA256,
        "tools_gateway_dependencies",
    )
    return run, before, expected


def tools_verifier_binding() -> dict:
    """Bind the selected driver, exact pytest invocation and executing source."""
    checkout = Path(__file__).resolve().parents[1]
    revision = git_revision(checkout)
    for directory in {str(Path(selector).parent) for selector in TOOLS_SELECTORS} - {"tests"}:
        path = checkout / directory / "conftest.py"
        require(not path.exists() and not path.is_symlink(), "tools_verifier_conftest")
    files = {
        *TOOLS_SELECTORS, *VERIFIER_FILES, "uv.lock",
        "mcp_server/cli/stdio_runner.py", "mcp_server/cli/tool_handlers.py",
        "mcp_server/cli/task_reindex.py", "mcp_server/core/repo_resolver.py",
        "mcp_server/storage/git_index_manager.py",
        "tests/mcp_tool_effect_evidence.py", "tests/integration/test_qdrant_auth_container.py",
        "scripts/semantic_canary.py",
    }
    checked = {}
    for name in sorted(files):
        path = checkout / name
        require(path.is_file() and path.resolve() == path, "tools_verifier_path")
        committed = subprocess.check_output(
            ["git", "cat-file", "blob", f"{revision}:{name}"],
            cwd=checkout, stderr=subprocess.DEVNULL, timeout=10,
        )
        require(committed == path.read_bytes(), "tools_verifier_bytes")
        checked[name] = hashlib.sha256(committed).hexdigest()
    return {
        "revision": revision,
        "files_sha256": projection_digest(checked),
        "invocation_sha256": projection_digest(list(PYTEST_OPTIONS + TOOLS_SELECTORS)),
    }


def installed_tools_catalog(installation: dict, root: Path) -> dict:
    """Read the tools/list producer directly from the admitted wheel installation."""
    loader = (
        "import json; from mcp_server.cli.stdio_runner import _build_tool_list; "
        "print(json.dumps({tool.name: tool.output_schema for tool in _build_tool_list()}))"
    )
    catalog = json.loads(subprocess.check_output(
        [installation["python"], "-I", "-c", loader], cwd=root,
        env={**os.environ, "PYTHON_DOTENV_DISABLED": "1", "MCP_SKIP_PLUGIN_PREINDEX": "true"},
        stderr=subprocess.DEVNULL, timeout=30,
    ))
    require(list(catalog) == list(CATALOG), "tools_listed_catalog_order")
    return catalog


def verify_tools_matrix(root: Path, candidate: dict, expected: dict) -> list[dict]:
    """Verify the common TOOLS matrix independently of the PMCP checkpoint."""
    installation = load(Path(candidate["install_root"]) / "install.json")
    wheel_catalog = installed_tools_catalog(installation, root)
    version = wheel_version(Path(candidate["wheel"]))
    entrypoint_sha256 = digest(Path(installation["entrypoint"]))
    installed = {}
    catalogs = {}
    case_index = []

    def retain(observation: dict, cases: dict, catalog: dict) -> None:
        for case_id, case in cases.items():
            tool = case_id.split(".")[1]
            case_index.append(tools_case_projection(case_id, observation, case, catalog.get(tool)))
    for suite_name, protocols, sessions, schema in (
        ("installed", ("2024-11-05", "2025-03-26", PMCP_PROTOCOL, JULY), {"cold", "ready"}, "installed"),
        ("effects", (PMCP_PROTOCOL, JULY), {"cold", "builder", "ready"}, "packaged_effects"),
    ):
        for protocol in protocols:
            path = root / f"tools-{suite_name}-{protocol}.json"
            observation = load(path)
            verify_tools_projection(observation)
            require(
                observation["schema"] == f"mcp_protocol_tools_{schema}.v3"
                and observation["source_revision"] == expected["source_revision"]
                and observation["wheel_sha256"] == expected["wheel_sha256"]
                and observation["protocol"] == protocol,
                "tools_installed_identity",
            )
            verify_tools_packaged_observation(
                observation, sessions=sessions, version=version,
                entrypoint_sha256=entrypoint_sha256,
            )
            if suite_name == "installed":
                require(
                    not {"fixture", "exclusion"} & observation.keys(),
                    "tools_installed_identity",
                )
                verify_tools_installed_cases(observation["cases"], observation["sessions"]["ready"]["catalog"])
                if protocol in (PMCP_PROTOCOL, JULY):
                    verify_tools_installed_refusal_controls(
                        observation, version=version, entrypoint_sha256=entrypoint_sha256,
                    )
                installed[protocol] = observation
                catalogs[protocol] = observation["sessions"]["ready"]["catalog"]
            else:
                require(
                    observation["fixture"] == "configured_loopback_qdrant"
                    and "exclusion" not in observation,
                    "tools_configured_fixture",
                )
                verify_tools_configured_cases(observation, protocol)
            require(
                all(session["catalog"] == catalogs[protocol] == wheel_catalog
                    for session in observation["sessions"].values()),
                "tools_listed_schema_identity",
            )
            retain(observation, observation["cases"], catalogs[protocol])

    injected = {}
    for node, spec in TOOLS_SUMMARY_REFUSAL_CASES.items():
        era, tool, _, _ = spec
        observation = load(root / TOOLS_NODE_WITNESSES[node])
        require(observation["output_schema"] == catalogs[era][tool], "tools_listed_schema_identity")
        verify_tools_writer_refusal_witness(observation, *spec)
        _, _, how, committed = spec
        retain(observation, {f"tools.{tool}.sync.{how}_{committed}": observation}, catalogs[era])
    for era in (PMCP_PROTOCOL, JULY):
        catalog = catalogs[era]
        for boundary in TOOLS_OWNER_REPLACEMENT_BOUNDARIES:
            observation = load(root / f"tools-reindex-owner-{era}-{boundary}.json")
            require(observation["output_schema"] == catalog["reindex"], "tools_listed_schema_identity")
            verify_tools_reindex_owner_replacement(observation, era, boundary)
            retain(observation, {
                f"tools.reindex.sync.owner_replaced_before_{boundary}": observation["case"],
            }, catalog)
        for slug, verify in (
            ("readiness", verify_tools_readiness_witness),
            ("shared-dispatch", verify_tools_shared_dispatch_witness),
            ("scope-refusals", verify_tools_scope_refusals),
        ):
            observation = load(root / f"tools-{slug}-{era}.json")
            require(
                all(tool in catalog and schema == catalog[tool]
                    for tool, schema in observation["schemas"].items()),
                "tools_listed_schema_identity",
            )
            verify(observation, era)
            retain(observation, observation["cases"], catalog)
        for slug, tool, verify in (
            ("search-refusals", "search_code", verify_tools_search_refusals),
            ("reindex-file", "reindex", verify_tools_reindex_file_outcomes),
        ):
            observation = load(root / f"tools-{slug}-{era}.json")
            require(observation["output_schema"] == catalog[tool], "tools_listed_schema_identity")
            verify(observation, era)
            retain(observation, observation["cases"], catalog)
        for slug, tool in (("search-timeout", "search_code"), ("sample-mixed", "summarize_sample")):
            observation = load(root / f"tools-{slug}-{era}.json")
            require(observation["output_schema"] == catalog[tool], "tools_listed_schema_identity")
            cases = verify_tools_nested_failure(observation, era, slug)
            retain(observation, cases, catalog)
        for name, variant in TOOLS_INJECTED_CASES.values():
            observation = read_tools_injected_effect(root, name, variant, era, catalog[name])
            injected[era, name, variant] = observation
            case_index.append(tools_case_projection(
                f"tools.{name}.sync.{variant}", observation, observation, catalog[name],
                omit_legacy_injected_rpc=True,
            ))
            if name == "write_summaries":
                case_index.extend(verify_tools_summary_zero_work(observation, catalog[name]))
    for variant in ("file", "unchanged", "cancelled_file", "cancelled_directory"):
        case_index.extend(verify_tools_worker_shapes(
            load(root / f"tools-reindex-worker-{variant}.json"), variant, catalogs,
        ))
    for node, scope in TOOLS_CANCELLED_OWNER_NODES.items():
        case_index.extend(verify_tools_cancelled_owner_replacement(
            load(root / TOOLS_NODE_WITNESSES[node]), scope, catalogs,
        ))
    blocker = root / "tools-injected-reindex-blocker.json"
    observation = load(blocker)
    require(
        observation["output_schema"] == catalogs[PMCP_PROTOCOL]["reindex"],
        "tools_listed_schema_identity",
    )
    verify_tools_reindex_blocker(observation)
    case_index.append(tools_case_projection(
        "tools.reindex.sync.scoped_semantic_blocker", observation, observation,
        catalogs[PMCP_PROTOCOL]["reindex"], omit_legacy_injected_rpc=True,
    ))
    retain(observation, {
        "tools.reindex.sync.scoped_semantic_failure": observation["directory_failure"],
    }, catalogs[PMCP_PROTOCOL])
    verify_tools_packaged_controls(
        installed[PMCP_PROTOCOL], injected[PMCP_PROTOCOL, "write_summaries", "overwrite"],
        version=version, entrypoint_sha256=entrypoint_sha256,
    )
    identity_fields = ("case_id", "protocol", "fixture", "evidence_kind")
    identities = [tuple(row[field] for field in identity_fields) for row in case_index]
    require(len(set(identities)) == len(case_index), "tools_duplicate_parity_row")
    return sorted(case_index, key=lambda row: tuple(row[field] for field in identity_fields))


def verify_tools_run(manifest_path: Path, root: Path) -> dict:
    run, before, expected = admit_tools_run(manifest_path, root)
    suite = load(root / "tools-pytest.json")
    keys(suite, {
        "schema", "manifest_sha256", "binding", "exit_status", "collected", "cases", "witness_sha256",
    }, "tools_suite")
    require(
        suite["schema"] == "mcp_protocol_tools_pytest.v2"
        and suite["manifest_sha256"] == digest(manifest_path)
        and suite["binding"] == tools_verifier_binding()
        and type(suite["exit_status"]) is int and suite["exit_status"] == 0,
        "tools_suite",
    )
    keys(suite["cases"], TOOLS_REQUIRED_NODES, "tools_suite_cases")
    collected = suite["collected"]
    require(
        isinstance(collected, list)
        and all(isinstance(node, str) and node.split("::", 1)[0] in TOOLS_SELECTORS for node in collected)
        and collected == sorted(set(collected))
        and {node.split("::", 1)[0] for node in collected} == set(TOOLS_SELECTORS)
        and TOOLS_REQUIRED_NODES.issubset(collected),
        "tools_suite_collection",
    )
    require(all(
        phases == {"setup": "passed", "call": "passed", "teardown": "passed"}
        for phases in suite["cases"].values()
    ), "tools_suite_outcome")
    witnesses = {
        filename: digest(private(root / filename))
        for filename in TOOLS_NODE_WITNESSES.values()
    }
    require(suite["witness_sha256"] == witnesses, "tools_suite_witnesses")
    candidate = load(Path(run["candidate_wire_manifest"]))
    case_index = verify_tools_matrix(root, candidate, expected)
    after = verify_pmcp_checkpoint(
        root / "pmcp-after-tools.json", expected, "after-tools", require_ingress=True,
    )
    require(before["nonce"] != after["nonce"], "tools_checkpoint_reuse")
    for session, baseline in before["sessions"].items():
        candidate = after["sessions"][session]
        for case in baseline["cases"]:
            require(baseline["cases"][case] == candidate["cases"][case], "tools_checkpoint_drift")
    audit_outputs(
        root, frozenset({manifest_path}),
        (root, Path(__file__).resolve().parents[1], Path(run["before_receipt"]).parent),
    )
    return {
        "schema": "mcp_protocol_tools_outcomes.v3",
        "scope": "selected_suite",
        "source_revision": expected["source_revision"],
        "wheel_sha256": expected["wheel_sha256"],
        "pmcp_before_sha256": run["before_sha256"],
        "pmcp_after_sha256": digest(root / "pmcp-after-tools.json"),
        "pytest_sha256": digest(root / "tools-pytest.json"),
        "witness_sha256": witnesses,
        "case_index": case_index,
    }


def verify_tools_run_supplement(
    manifest_path: Path, root: Path, *,
    gateway_executable: Path | None = None, gateway_wheel: Path | None = None,
) -> dict:
    """Bind the supplemental comparison to the admitted candidate runtime."""
    _, _, expected = admit_tools_run(manifest_path, root)
    require((gateway_executable is None) == (gateway_wheel is None), "tools_supplement_gateway_inputs")
    if gateway_executable is not None and gateway_wheel is not None:
        require(
            gateway_executable.is_absolute() and gateway_executable.resolve() == gateway_executable
            and gateway_executable.is_file() and os.access(gateway_executable, os.X_OK),
            "tools_supplement_gateway_executable",
        )
        require(digest(private(gateway_wheel)) == expected["gateway_wheel_sha256"],
                "tools_supplement_gateway_wheel")
        dependencies = pmcp_dependency_digest(gateway_executable, gateway_wheel)
        require(dependencies == expected["gateway_dependencies_sha256"],
                "tools_supplement_gateway_dependencies")
        expected = {**expected, "gateway_entrypoint_sha256": digest(gateway_executable)}
    after_path = root / "pmcp-supplement-after-tools.json"
    collector_revision = tools_verifier_binding()["revision"]
    if digest(private(after_path)) == TOOLS_ARCHIVED_SUPPLEMENT_SHA256:
        collector_revision = TOOLS_ARCHIVED_SUPPLEMENT_COLLECTOR
        # The archived launcher has the hosted installation's absolute shebang.
        # Admission above checks the current installation against the same wheel
        # and dependencies. Use the original launcher binding for the replay.
        expected = {
            **expected, "gateway_entrypoint_sha256": TOOLS_ARCHIVED_SUPPLEMENT_ENTRYPOINT_SHA256,
        }
    comparison = verify_pmcp_supplement_pair(
        root / "pmcp-supplement-before.json",
        after_path,
        expected,
        collector_revision=collector_revision,
    )
    comparison_path = private(root / "pmcp-supplement-comparison.json")
    require(load(comparison_path) == comparison, "tools_supplement_comparison")
    return comparison


def verify_tools_full(
    manifest_path: Path, root: Path, *,
    gateway_executable: Path | None = None, gateway_wheel: Path | None = None,
) -> dict:
    """Bind the per-tool witnesses, live checkpoint and task comparison to one candidate."""
    observed = verify_tools_run(manifest_path, root)
    comparison = verify_tools_run_supplement(
        manifest_path, root, gateway_executable=gateway_executable, gateway_wheel=gateway_wheel,
    )
    require(
        comparison["candidate_wheel_sha256"] == observed["wheel_sha256"]
        and comparison["candidate_source_revision"] == observed["source_revision"],
        "tools_full_candidate_identity",
    )
    return {
        **observed,
        "scope": "full_suite",
        "pmcp_retrospective_baseline_sha256": comparison["baseline_sha256"],
        "pmcp_supplement_candidate_sha256": comparison["candidate_sha256"],
        "pmcp_supplement_comparison_sha256": digest(root / "pmcp-supplement-comparison.json"),
    }


def tasks_matrix_nodes() -> frozenset[str]:
    return frozenset(
        node for node in TOOLS_REQUIRED_NODES
        if node.split("::", 1)[0] in TASKS_SELECTORS["installed-tools-matrix"]
    )


_TASK_RACE_PREFIX = "tests/test_mcp_task_registry_settlement.py::"
_TASK_WRITER_PREFIX = "tests/test_mcptasks_reindex.py::test_checkpoint_ownership_across_real_reindex_writers"
TASKS_OBSERVATIONS = {
    "task-races": {
        **{
            _TASK_RACE_PREFIX + f"test_ttl_crossing_drain_without_parked_readers[{arm}]": {
                "readers_during_drain": 0, "drained_past_wire_ttl": True,
                "retrieved_after_settlement": arm == "polling-only", "slot_reused": True,
            }
            for arm in ("polling-only", "no-readers")
        },
        _TASK_RACE_PREFIX + "test_both_reader_orders_hold_pins_until_copy": {
            "pins_before_copy": [2, 1], "pins_after_copy": 0,
            "identical_results": True, "slot_reused": True,
        },
    },
    "legacy-storage": {
        _TASK_WRITER_PREFIX + "[waiting-writer]": {
            "checkpoint_unchanged": True, "generation_unchanged": True,
            "unpublished_marker_absent": True, "fence_reacquired": True,
            "contender_disposition": "failed",
        },
        _TASK_WRITER_PREFIX + "[late-finalizer]": {
            "checkpoint_unchanged": True, "owner_clear_preceded_next_lock": True,
            "generation_published": True, "fence_reacquired": True,
        },
    },
}


_TASK_SUMMARY_PREFIX = (
    "tests/test_mcptasks_write_summaries.py::test_real_summary_batch_fence_and_visibility"
)
for _summary_case, _commits, _target_owner, _contender, _refusal in (
    ("commit-during-drain", 3, "request", "busy", None),
    ("rollback-during-drain", 1, None, "busy", None),
    ("identical-keys", 1, "competitor", None, None),
    ("writer-busy", 1, None, "busy", "writer_busy"),
    ("rebuild-fenced", 1, None, "busy", "rebuild_in_progress"),
):
    TASKS_OBSERVATIONS["legacy-storage"][f"{_TASK_SUMMARY_PREFIX}[{_summary_case}]"] = {
        "request_ids": [2, 3, 4],
        "related_task": True,
        "terminal": "cancelled",
        "is_error": bool(_refusal),
        "domain_code": _refusal,
        "committed": _commits,
        "persisted": None if _refusal else True,
        "provider_contender": "acquired",
        "transaction_contender": _contender,
        "final_contender": "acquired",
        "before_rows": {"preexisting": "fixture:prior", "earlier": "request:earlier"},
        "after_rows": {
            "preexisting": "fixture:prior", "earlier": "request:earlier",
            **({f"target-{index}": f"{_target_owner}:target-{index}" for index in (1, 2)}
               if _target_owner else {}),
        },
    }


TASKS_OBSERVATIONS["legacy-storage"][f"{_TASK_SUMMARY_PREFIX}[zero-work]"] = {
    "request_ids": [2, 3, 4],
    "related_task": True,
    "terminal": "completed",
    "is_error": False,
    "domain_code": None,
    "committed": 0,
    "persisted": False,
    "provider_contender": None,
    "transaction_contender": None,
    "final_contender": "acquired",
    "before_rows": {"preexisting": "fixture:prior"},
    "after_rows": {"preexisting": "fixture:prior"},
}


_TASK_CLEANUP_NODE = (
    "tests/test_mcptasks_reindex.py::test_checkpoint_cleanup_failure_after_file_publication"
)
_TASK_SUMMARY_PAIR_PREFIX = (
    "tests/test_mcptasks_write_summaries.py::test_ordinary_and_task_summary_failure_match"
)
TASKS_OBSERVATIONS["legacy-storage"][_TASK_CLEANUP_NODE] = {
    "request_ids": [2, 3, 4], "related_task": True, "terminal": "failed", "generic_error": True,
}
for _case, _writer_outcome, _code in (
    ("sqlite-locked", "sqlite_busy", None),
    ("writer-busy", "writer-busy", "writer_busy"),
    ("rebuild-fenced", "rebuild-fenced", "rebuild_in_progress"),
):
    TASKS_OBSERVATIONS["legacy-storage"][f"{_TASK_SUMMARY_PAIR_PREFIX}[{_case}]"] = {
        "request_ids": [2, 3, 4, 5], "writer_outcomes": [_writer_outcome] * 2,
        "same_result": True, "related_task": True, "terminal": "failed",
        "code": _code, "readiness": "ready" if _code else None,
        "committed": 0 if _code else None,
    }


_TASK_SUMMARY_COUNTER_NODE = (
    "tests/test_mcptasks_write_summaries.py::test_ordinary_and_task_attempted_missing_count_matches"
)
_TASK_SUMMARY_COUNTER_PAYLOAD = {
    "chunks_summarized": 0, "limit": 1, "model_used": "fixture-model",
    "semantic_vectors_written": False, "summary_chunks_attempted": 1,
    "summary_missing_chunks": 1,
}
TASKS_OBSERVATIONS["legacy-storage"][_TASK_SUMMARY_COUNTER_NODE] = {
    "request_ids": [2, 3, 4, 5],
    "attempted_work": [["first"], ["first"]],
    "row_counts": [[2, 0], [2, 0], [2, 0]],
    "ordinary": {**_TASK_SUMMARY_COUNTER_PAYLOAD, "persisted": True},
    "retrieved": {**_TASK_SUMMARY_COUNTER_PAYLOAD, "persisted": False},
    "related_task": True,
    "terminal": "completed",
}


_TASK_SUMMARY_BUDGET_NODE = (
    "tests/test_mcptasks_write_summaries.py::test_ordinary_and_task_summary_budget_match"
)
_TASK_SUMMARY_BUDGET_CASES = set()
for _case, _limit, _attempts, _committed in (
    ("binding", 1, ["first"], ["first"]),
    ("nonbinding", 2, ["first", "second"], ["first", "second"]),
    ("mixed", 2, ["first", "second", "second"], ["first"]),
):
    for _order in ("ordinary", "task"):
        _node = f"{_TASK_SUMMARY_BUDGET_NODE}[{_case}-{_order}-first]"
        _other = "task" if _order == "ordinary" else "ordinary"
        _pair = {
            "before": {}, "after": {key: f"fixture:{key}" for key in _committed},
            "attempts": _attempts,
            "payload": {
                "chunks_summarized": len(_committed), "limit": _limit,
                "model_used": "fixture-model", "persisted": True,
                "semantic_vectors_written": False,
                "summary_chunks_attempted": len(_attempts),
                "summary_missing_chunks": len(_attempts) - len(_committed),
            },
        }
        TASKS_OBSERVATIONS["legacy-storage"][_node] = {
            "order": [_order, _other], "related_task": True, "terminal": "completed",
            "routes": {
                "ordinary": {**_pair, "request_ids": [2]},
                "task": {**_pair, "request_ids": [2, 3, 4]},
            },
        }
        _TASK_SUMMARY_BUDGET_CASES.add(_node)


def tasks_observation_roles(node: str) -> set[str]:
    if node.startswith((_TASK_WRITER_PREFIX, _TASK_SUMMARY_PREFIX)):
        return {"writer", "reader", "contender", "retrieval"}
    if node in {_TASK_CLEANUP_NODE, _TASK_SUMMARY_COUNTER_NODE}:
        return {"writer", "reader", "retrieval"}
    if node.startswith(_TASK_SUMMARY_PAIR_PREFIX):
        return {"writer", "retrieval"}
    return set()


def verify_tasks_observation(node: str, observation: dict) -> None:
    expected = next((rows[node] for rows in TASKS_OBSERVATIONS.values() if node in rows), None)
    roles = tasks_observation_roles(node)
    if roles:
        ids = observation.get("observation_ids")
        keys(ids, roles, "tasks_observation_roles")
        require(
            all(type(value) is str and re.fullmatch(r"[a-z0-9-]+:[a-z0-9-]+", value)
                for value in ids.values()) and len(set(ids.values())) == len(roles),
            "tasks_observation_ids",
        )
        observation = {key: value for key, value in observation.items() if key != "observation_ids"}
    if node == _TASK_CLEANUP_NODE:
        keys(observation, set(expected) | {"before", "at_cleanup", "after"},
             "tasks_cleanup_fields")
        before, after = observation["before"], observation["after"]
        require(
            all(type(pair) is list and len(pair) == 2 and is_digest(pair[0], 32)
                for pair in (before, after))
            and before[0] != after[0] and before[1] is False and after[1] is True
            and observation["at_cleanup"] == after,
            "tasks_cleanup_publication",
        )
        observation = {key: observation[key] for key in expected}
    if node.startswith(_TASK_WRITER_PREFIX):
        keys(observation, set(expected) | {"checkpoints", "generations"}, "tasks_checkpoint_fields")
        checkpoints = observation["checkpoints"]
        generations = observation["generations"]
        waiting = node.endswith("[waiting-writer]")
        require(type(checkpoints) is list and len(checkpoints) == 3
                and checkpoints[0] == checkpoints[1]
                and type(generations) is list and len(generations) == (2 if waiting else 3),
                "tasks_checkpoint_order")
        for checkpoint in checkpoints:
            keys(checkpoint, {"state_sha256", "temporary_sha256", "last_completed_path",
                              "remaining_paths"}, "tasks_checkpoint_snapshot")
            require(checkpoint["temporary_sha256"] is None
                    and (checkpoint["state_sha256"] is None or is_digest(checkpoint["state_sha256"]))
                    and (checkpoint["state_sha256"] is None)
                    == (checkpoint["last_completed_path"] is None),
                    "tasks_checkpoint_digest")
        scope = "first" if waiting else "second"
        paths = {f"{scope}/left/marker.py", f"{scope}/right/marker.py"}
        path = checkpoints[0]["last_completed_path"]
        require(is_digest(checkpoints[0]["state_sha256"]) and path in paths
                and checkpoints[0]["remaining_paths"] == sorted(paths - {path}),
                "tasks_checkpoint_progress")
        require(all(value is None or is_digest(value, 32) for value in generations),
                "tasks_checkpoint_generation")
        if waiting:
            require(is_digest(generations[0], 32) and generations[0] == generations[1],
                    "tasks_checkpoint_generation")
            require(checkpoints[-1] == checkpoints[0], "tasks_checkpoint_retention")
        else:
            require(len(set(generations)) == 3 and all(is_digest(g, 32) for g in generations[1:])
                    and checkpoints[-1] == {"state_sha256": None, "temporary_sha256": None,
                                            "last_completed_path": None, "remaining_paths": []},
                    "tasks_checkpoint_publication")
        observation = {key: observation[key] for key in expected}
    require(
        expected is not None and projection_digest(observation) == projection_digest(expected),
        "tasks_observation",
    )


def admit_tasks_run(manifest_path: Path, root: Path) -> tuple[dict, dict]:
    manifest = preflight(manifest_path, root, "TASKS")
    verify_measure_resources()
    require(manifest["source_revision"] == manifest["verifier_revision"], "tasks_exact_head")
    checkout = Path(__file__).resolve().parents[1]
    for revision in (TASKS_LANDED_TOOLS, TASKS_QUALIFIED_TOOLS):
        tree = subprocess.check_output(
            ["git", "rev-parse", f"{revision}^{{tree}}"], cwd=checkout,
            stderr=subprocess.DEVNULL, text=True, timeout=10,
        ).strip()
        require(tree == TASKS_TOOLS_TREE, "tasks_tools_tree")
    require(subprocess.run(
        ["git", "merge-base", "--is-ancestor", TASKS_LANDED_TOOLS, manifest["source_revision"]],
        cwd=checkout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
    ).returncode == 0, "tasks_landed_ancestry")
    inputs = manifest["tasks"]
    keys(inputs, set(TASKS_UPSTREAM_INPUTS) | {"gateway_executable", "gateway_wheel"})
    receipts = {}
    for key, expected in TASKS_UPSTREAM_INPUTS.items():
        path = private(Path(inputs[key]))
        require(not path.is_relative_to(root), "tasks_upstream_is_replay")
        require(digest(path) == expected, "tasks_upstream_digest")
        receipts[key] = load(path)
    outcomes = receipts["tool_outcomes"]
    require(
        outcomes["scope"] == "full_suite" and len(outcomes["case_index"]) == 373
        and outcomes["source_revision"] == TASKS_QUALIFIED_TOOLS
        and outcomes["pmcp_before_sha256"] == TASKS_UPSTREAM_INPUTS["before"]
        and outcomes["pmcp_after_sha256"] == TASKS_UPSTREAM_INPUTS["after_tools"]
        and outcomes["pmcp_retrospective_baseline_sha256"] == TASKS_UPSTREAM_INPUTS["retrospective"]
        and projection_digest(outcomes["case_index"]) == TASKS_TOOLS_CASES,
        "tasks_tools_matrix",
    )
    after = receipts["after_tools"]
    gateway_wheel = private(Path(inputs["gateway_wheel"]))
    gateway = Path(inputs["gateway_executable"])
    require(
        gateway.is_absolute() and gateway.resolve() == gateway and os.access(gateway, os.X_OK)
        and digest(gateway_wheel) == after["gateway_wheel_sha256"]
        and manifest["wheel_sha256"] != outcomes["wheel_sha256"]
        and pmcp_configuration_digest() == after["config_sha256"]
        and pmcp_dependency_digest(gateway, gateway_wheel) == after["gateway_dependencies_sha256"],
        "tasks_gateway_identity",
    )
    require(
        manifest["fixture_sha256"] == projection_digest({
            path: digest(checkout / path)
            for path in (
                "tests/test_mcp_task_registry_settlement.py", "tests/test_mcp_task_result_contract.py",
                "tests/test_mcptasks_reindex.py", "tests/test_mcptasks_write_summaries.py",
                "tests/smoke/test_mcp_pmcp_consumer.py", "tests/fixtures/mcp/2025-11-25.schema.json",
            )
        })
        and manifest["config_sha256"] == digest(checkout / "scripts/check_mcp_protocol_phase.sh"),
        "tasks_fixture_binding",
    )
    return manifest, outcomes


# SHA-256 of each sorted node-ID inventory. These are qualification inputs,
# independent of pytest's collection and phase reports.
TASKS_COLLECTION_SHA256 = {
    "task-races": "0432e56708b5992b61f7b80dbe8337d46769f34f36fcc106800ac0ec0274f2c7",
    "legacy-storage": "6fbde87035494d87d2794d5a07c740a74581859d925ab4235e966118f37b0d2e",
    "installed-tools-matrix": "bf27b0d229105c81a1700c51cf2f4aba78edc7f7c62e4ddf8493c456545aba93",
    "pmcp-after-tasks": "d0e623a8ba5a61b6f9421bde5a50850fdd2c6a051603d8f501bfe43c270265fe",
    "task-controls": "3b53ef3bf086c14195aac1bf5acf6cfd20c51287132756126c324fdbde804b20",
    "task-docs": "894068e39ae908fcff19c62d8bed22f057bd575f8eebec4d1c5c7478c2e114e6",
}


# The reviewed Dec 12 selectors added twelve CLAIMS controls and one docs
# check. The original R4 digests above still govern v1 evidence.
TASKS_INVENTORY_REVISION = "a178e8a83e4d33dc49d0ff933867f9696f91537c"
TASKS_COLLECTION_V2 = {
    **TASKS_COLLECTION_SHA256,
    "task-controls": "e473af260279cb74e910b0a70ec95bc832141a9116bf7b4fdb2cfbf86059ee5a",
    "task-docs": "1cfbd41d8dd6f2681d0c5345cdeba5345bb4dd87ae320e2f4fa327eb87673ecf",
}


def tasks_collection_pins(manifest: dict) -> dict[str, str]:
    """Select expectations solely from the qualification contract."""
    if manifest.get("schema", "mcp_protocol_run.v1") == "mcp_protocol_run.v1":
        require("inventory_revision" not in manifest, "tasks_inventory_version")
        return TASKS_COLLECTION_SHA256
    require(manifest["schema"] == "mcp_protocol_run.v2"
            and manifest.get("inventory_revision") == TASKS_INVENTORY_REVISION,
            "tasks_inventory_version")
    return TASKS_COLLECTION_V2


def preflight_collections(
    root: Path, groups: dict[str, tuple[str, ...]], expected: dict[str, str],
) -> None:
    """Collect the exact groups serially without starting any evidence producer."""
    keys(expected, set(groups), "collection_groups")
    checkout = Path(__file__).resolve().parents[1]
    for name, selectors in groups.items():
        with tempfile.TemporaryDirectory(prefix="pytest-scratch.", dir=root) as directory:
            scratch = Path(directory)
            report = scratch / "collection.json"
            env = {
                **os.environ, "PYTEST_ADDOPTS": "", "PYTEST_PLUGINS": "",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "MCP_PROTOCOL_COLLECTION": str(report),
                "MCP_PROTOCOL_PHASE": "TASKS" if name in TASKS_SELECTORS else "CLAIMS",
                "MCP_PROTOCOL_PYTEST_INVOCATION": name,
                "TMPDIR": directory, "TEMP": directory, "TMP": directory,
                "PYTEST_DEBUG_TEMPROOT": directory, "ARTIFACT_LOCAL_CACHE_DIR": str(scratch / "artifacts"),
                "XDG_CACHE_HOME": str(scratch / "cache"), "XDG_STATE_HOME": str(scratch / "state"),
            }
            result = subprocess.run(
                [sys.executable, "-m", "pytest", *PYTEST_OPTIONS, "--collect-only", *selectors],
                cwd=checkout, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            require(result.returncode == 0 and report.exists(), f"collection_failed_{name}")
            require(load(report) == {"group": name, "nodes_sha256": expected[name]},
                    f"collection_drift_{name}")
            audit_fixture_tree(scratch, allow_discard_sink=True)


def verify_task_observation_ids(observations: dict) -> None:
    """A storage observation can witness only one fixture and role."""
    ids = [
        observation_id
        for observation in observations.values()
        for observation_id in observation.get("observation_ids", {}).values()
    ]
    require(len(ids) == len(set(ids)), "tasks_observation_ids")


def verify_tasks_collection(root: Path, manifest_path: Path, manifest: dict, name: str) -> dict:
    suite = load(root / f"{name}-pytest.json")
    keys(suite, {
        "schema", "manifest_sha256", "binding", "invocation", "exit_status",
        "collected", "cases", "witness_sha256", "observations",
    }, "tasks_pytest_fields")
    selectors = TASKS_SELECTORS[name]
    require(
        suite["schema"] == "mcp_protocol_tasks_pytest.v2"
        and suite["manifest_sha256"] == digest(manifest_path)
        and suite["binding"] == binding(manifest) and suite["invocation"] == name
        and type(suite["exit_status"]) is int and suite["exit_status"] == 0,
        "tasks_pytest_binding",
    )
    collected = suite["collected"]
    require(
        type(collected) is list and bool(collected)
        and collected == sorted(set(collected))
        and projection_digest(collected) == tasks_collection_pins(manifest)[name]
        and all(any(node == selector or node.startswith(selector + "::") for selector in selectors)
                for node in collected)
        and all(any(node == selector or node.startswith(selector + "::") for node in collected)
                for selector in selectors),
        "tasks_pytest_collection",
    )
    required = tasks_matrix_nodes() if name == "installed-tools-matrix" else set(collected)
    keys(suite["cases"], set(required), "tasks_pytest_cases")
    require(required.issubset(collected) and all(
        phases == {"setup": "passed", "call": "passed", "teardown": "passed"}
        for phases in suite["cases"].values()
    ), "tasks_pytest_outcome")
    witnesses = {
        TOOLS_NODE_WITNESSES[node] for node in required if node in TOOLS_NODE_WITNESSES
    }
    if name == "pmcp-after-tasks":
        witnesses.add("pmcp-after-tasks.json")
    require(suite["witness_sha256"] == {
        filename: digest(private(root / filename)) for filename in witnesses
    }, "tasks_pytest_witnesses")
    keys(suite["observations"], set(TASKS_OBSERVATIONS.get(name, {})), "tasks_observation_coverage")
    verify_task_observation_ids(suite["observations"])
    for node, observation in suite["observations"].items():
        require(node in required, "tasks_observation_collection")
        verify_tasks_observation(node, observation)
    return suite


_TASKS_LOCAL_WRAPPERS = {
    "catalog": "catalog_search", "describe": "describe",
    "unknown_tool": "invoke", "invalid_args": "invoke",
    "unknown_cancel": "tasks_cancel",
    **{f"forbidden_{tool}": "invoke" for tool in (
        "task", "get_status", "handshake", "search_code", "summarize_sample", "symbol_lookup",
    )},
}
_TASKS_BASE_BACKEND = {
    **{key: PMCP_BACKEND_OUTCOMES[key] for key in ("ordinary", "later", "unknown_get", "unknown_result")},
    "invalid_cursor": ("tasks/list", None, -32602, None),
}
_TASKS_GATED_BACKEND = {
    **{key: PMCP_BACKEND_OUTCOMES[key] for key in ("wrong_secret", "authorized")},
    "locked": ("tasks/list", None, -32600, None),
    "still_locked": ("tasks/list", None, -32600, None),
    "locked_unknown_get": ("tasks/get", None, -32600, None),
    "locked_unknown_result": ("tasks/result", None, -32600, None),
}


_TASKS_SAFE_FAULT_SHA256 = projection_digest({
    "code": -32602,
    "message": "TASKS fixture settled safe fault",
    "data": {"retryable": False, "fixture": "injected-reindex-worker"},
})


def verify_tasks_pmcp_client(label: str, session: dict) -> None:
    keys(session, {
        "backend_protocol", "gateway_protocol", "cases", "correlation", "direct_task_controls",
        "direct_unknown_method", "direct_unknown_tool", "installed_startup_verified", "startup",
    } | ({"paired_file_failure", "safe_fault_fixture"} if label == "gated" else set()), "tasks_pmcp_session")
    if label == "gated":
        fixture = session["safe_fault_fixture"]
        consumer = Path(__file__).resolve().parents[1] / "tests/smoke/test_mcp_pmcp_consumer.py"
        require(fixture == {
            "kind": "test_side_injected_installed_worker",
            "source_sha256": digest(consumer),
            "error_sha256": _TASKS_SAFE_FAULT_SHA256,
        }, "tasks_pmcp_safe_fixture")
        paired = session["paired_file_failure"]
        keys(paired, {"requests", "error_code", "mutation_performed", "related_task",
                      "terminal", "paths_match"}, "tasks_pmcp_paired_fields")
        requests = paired["requests"]
        require(type(requests) is list and len(requests) == 4
                and all(type(request) is int and request > 1 for request in requests)
                and requests == list(range(requests[0], requests[0] + 4))
                and paired["error_code"] == "reindex_failed"
                and paired["mutation_performed"] is False and paired["related_task"] is True
                and paired["terminal"] == "failed" and paired["paths_match"] is True,
                "tasks_pmcp_paired_file_failure")
    require(session["gateway_protocol"] == PMCP_PROTOCOL, "tasks_pmcp_protocol")
    for name, code in (("direct_unknown_method", -32601), ("direct_unknown_tool", -32602)):
        require(session[name] == {"rpc_code": code, "tool_error": None, "protocol": None},
                "tasks_pmcp_direct_unknown")
    wrappers = dict(_TASKS_LOCAL_WRAPPERS)
    backend = dict(_TASKS_BASE_BACKEND)
    successes = {"ordinary", "later"}
    if label == "gated":
        wrappers["locked_unknown_cancel"] = "tasks_cancel"
        backend.update(_TASKS_GATED_BACKEND)
        successes.update(("wrong_secret", "authorized"))
    for case, (method, _, _, _) in backend.items():
        wrappers[case] = "invoke" if method == "tools/call" else method.replace("/", "_")
    if label == "capacity":
        wrappers.update({f"fill_{index:03}_start": "invoke" for index in range(256)})
        wrappers.update(capacity="invoke", summary_at_capacity="invoke",
                        capacity_first_working="tasks_get", capacity_last_working="tasks_get")
        successes.update(set(wrappers) - set(_TASKS_LOCAL_WRAPPERS) - set(backend))
    else:
        lifecycle = {
            "active_start": "invoke", "active_cancel": "tasks_cancel",
            "active_before_release": "tasks_get", "active_result": "tasks_result",
            "active_terminal": "tasks_get", "readmitted_start": "invoke",
            "readmitted_result": "tasks_result", "readmitted_terminal": "tasks_get",
            "terminal_cancel": "tasks_cancel",
        }
        if label == "gated":
            lifecycle.update(failed_start="invoke", failed_result="tasks_result",
                             failed_terminal="tasks_get", race_start="invoke",
                             race_result="tasks_result", race_terminal="tasks_get")
            lifecycle.update(safe_fault_start="invoke", safe_fault_settled="tasks_get")
            wrappers.update(race_cancel="tasks_cancel", safe_fault_result="tasks_result")
        wrappers.update(lifecycle)
        successes.update(lifecycle)
    keys(session["cases"], set(wrappers), "tasks_pmcp_client_inventory")
    storage = {"readmission_storage"} if label != "capacity" else set()
    keys(session["correlation"], set(wrappers) | storage, "tasks_pmcp_correlation_inventory")
    proofs = {case: session["correlation"][case] for case in wrappers}
    verify_pmcp_correlation({**session, "correlation": proofs}, tasks_phase=True)
    for case, record in session["cases"].items():
        keys(record, {"wrapper", "ok", "envelope", "backend"}, "tasks_pmcp_client_fields")
        require(record["wrapper"] == f"gateway.{wrappers[case]}"
                and record["ok"] is (case in successes)
                and record["envelope"] == {"rpc_code": None, "tool_error": False, "protocol": None},
                "tasks_pmcp_client_outcome")
        for frame in record["backend"]:
            keys(frame, PMCP_ENVELOPE_FIELDS | {"method", "tool"}, "tasks_pmcp_backend_fields")
            verify_pmcp_envelope({key: frame[key] for key in PMCP_ENVELOPE_FIELDS})
        if case in backend:
            require([tuple(frame[key] for key in ("method", "tool", "rpc_code", "tool_error"))
                     for frame in record["backend"]] == [backend[case]], "tasks_pmcp_backend_outcome")
            proof = proofs[case]
            require(proof["usable_result"] is (case in successes), "tasks_pmcp_result_presence")
            if case.startswith("locked") or case == "still_locked":
                require(proof["events"][-1]["handshake_required"] is True, "tasks_pmcp_denial")
        if case in _TASKS_LOCAL_WRAPPERS or case in {"locked_unknown_cancel", "terminal_cancel"}:
            require(not record["backend"] and proofs[case]["usable_result"] is False,
                    "tasks_pmcp_local_outcome")


def verify_tasks_pmcp(root: Path, manifest_path: Path, manifest: dict) -> dict:
    receipt = load(root / "pmcp-after-tasks.json")
    keys(receipt, {
        "schema", "checkpoint", "source_revision", "wheel_sha256", "manifest_sha256",
        "gateway_wheel_sha256", "gateway_entrypoint_sha256", "gateway_dependencies_sha256",
        "elapsed_ns", "sessions", "projection_sha256",
    }, "tasks_pmcp_fields")
    verify_tools_projection(receipt)
    require(
        receipt["schema"] == "mcp_protocol_pmcp_after_tasks.v2"
        and receipt["checkpoint"] == "after-tasks"
        and receipt["source_revision"] == manifest["source_revision"]
        and receipt["wheel_sha256"] == manifest["wheel_sha256"]
        and receipt["manifest_sha256"] == digest(manifest_path)
        and receipt["gateway_wheel_sha256"] == digest(Path(manifest["tasks"]["gateway_wheel"]))
        and receipt["gateway_entrypoint_sha256"] == digest(Path(manifest["tasks"]["gateway_executable"]))
        and receipt["gateway_dependencies_sha256"] == TOOLS_ORIGINAL_GATEWAY_DEPENDENCIES_SHA256
        and type(receipt["elapsed_ns"]) is int and 0 < receipt["elapsed_ns"] <= 30 * 60 * 10**9,
        "tasks_pmcp_binding",
    )
    sessions = receipt["sessions"]
    keys(sessions, {"open", "gated", "capacity"}, "tasks_pmcp_sessions")

    def forwarded(cases: dict, label: str, method: str, *, origin: int | None = None) -> dict:
        case = cases[label]
        events = case["events"]
        require(case["disposition"] == "forwarded" and (
            len(events) == 2 or (method == "tasks/result" and len(events) == 4)
        ),
                "tasks_pmcp_forwarding")
        ingress, egress = events[:2]
        require(
            ingress["event"] == "ingress" and ingress["method"] == method
            and egress["event"] == "egress"
            and ingress["request"] == egress["request"]
            and (origin is None or ingress["task_origin"] == origin),
            "tasks_pmcp_correlation",
        )
        if len(events) == 4:
            followup, reply = events[2:]
            require(
                followup["event"] == "ingress" and followup["method"] == "tasks/get"
                and followup["task_origin"] == origin and reply["event"] == "egress"
                and reply["request"] == followup["request"] > egress["request"],
                "tasks_pmcp_result_followup",
            )
        return egress

    for label, session in sessions.items():
        verify_tasks_pmcp_client(label, session)
        require(session["installed_startup_verified"] is True and session["backend_protocol"] == PMCP_PROTOCOL,
                "tasks_pmcp_installed")
        startup = session["startup"]
        keys(startup, {"event", "workers", "memory_bytes", "python", "mcp", "mcp_types"})
        require(
            startup["event"] == "installed_startup_verified"
            and all(type(startup[field]) is int and startup[field] == value for field, value in CAPS.items())
            and startup["mcp"] == startup["mcp_types"] == "2.3.0"
            and len(startup["python"]) == 3 and startup["python"] >= [3, 14, 0],
            "tasks_pmcp_child_caps",
        )
        cases = session["correlation"]
        direct_expected = {f"invalid_{method}": -32602 for method in ("get", "result", "cancel", "list")}
        direct_expected.update({
            f"forbidden_{tool}": -32601
            for tool in ("symbol_lookup", "search_code", "get_status", "list_plugins", "summarize_sample")
        })
        if label == "gated":
            direct_expected["forbidden_handshake"] = -32601
            direct_expected["completion_first_cancel"] = -32602
            direct_expected.update({f"july_{method}": -32601 for method in ("get", "result", "list", "cancel")})
            direct_expected.update({
                f"locked_{method}": -32600 for method in ("get", "result", "cancel", "list")
            })
        require(session["direct_task_controls"] == {
            case: {"rpc_code": code, "tool_error": None, "protocol": None}
            for case, code in direct_expected.items()
        }, "tasks_pmcp_direct_controls")
        require(forwarded(cases, "ordinary", "tools/call")["tool_error"] is False,
                "tasks_pmcp_control")
        if label == "gated":
            auth_cases = ("locked", "wrong_secret", "still_locked",
                          "locked_unknown_get", "locked_unknown_result", "authorized")
            gateway_order = [cases[case]["gateway_request"] for case in auth_cases]
            backend_order = [cases[case]["events"][0]["request"] for case in auth_cases]
            require(gateway_order == sorted(gateway_order)
                    and backend_order == sorted(backend_order), "tasks_pmcp_auth_order")
        admission_ids: dict[int, str] = {}

        def admission(case: str) -> int:
            reply = forwarded(cases, case, "tools/call")
            proof = cases[case]
            request = proof["events"][0]
            task = reply["task_sha256"]
            require(is_digest(task) and task == proof["client_task_sha256"]
                    and task not in admission_ids.values()
                    and request["tool"] == "reindex" and request["task_mode"] is True
                    and request["task_origin"] is None
                    and reply["rpc_code"] is None and reply["tool_error"] is None
                    and reply["task_status"] == proof["gateway"]["task_status"] == "working"
                    and proof["usable_result"] is False, "tasks_pmcp_admission")
            admission_ids[reply["request"]] = task
            return reply["request"]

        def result(case: str, origin: int, status: str, *, error: bool = False) -> int:
            reply = forwarded(cases, case, "tasks/result", origin=origin)
            proof = cases[case]
            task = admission_ids[origin]
            require(reply["rpc_code"] is None and reply["tool_error"] is error
                    and reply["reindex_failed"] is proof["client_reindex_failed"] is error
                    and proof["usable_result"] is True
                    and proof["gateway"]["task_status"] == status
                    and len(proof["events"]) == 4
                    and proof["events"][0]["task_sha256"] == reply["related_task_sha256"] == task
                    and proof["events"][2]["task_sha256"] == proof["events"][-1]["task_sha256"]
                    == proof["client_task_sha256"] == task
                    and proof["events"][-1]["task_status"] == status
                    and proof["events"][-1]["rpc_code"] is None, "tasks_pmcp_result")
            return reply["request"]

        def status(case: str, origin: int, expected: str, method: str = "tasks/get") -> int:
            reply = forwarded(cases, case, method, origin=origin)
            proof = cases[case]
            require(reply["rpc_code"] is None and reply["tool_error"] is None
                    and reply["task_status"] == proof["gateway"]["task_status"] == expected
                    and proof["events"][0]["task_sha256"] == reply["task_sha256"]
                    == proof["client_task_sha256"] == admission_ids[origin],
                    "tasks_pmcp_status")
            return reply["request"]

        if label == "capacity":
            origins = [admission(f"fill_{index:03}_start") for index in range(256)]
            refused = forwarded(cases, "capacity", "tools/call")
            summary = forwarded(cases, "summary_at_capacity", "tools/call")
            require(all(
                cases[case]["events"][0]["tool"] == tool
                and cases[case]["events"][0]["task_mode"] is True
                for case, tool in (("capacity", "reindex"), ("summary_at_capacity", "write_summaries"))
            ), "tasks_pmcp_refusal_mode")
            require(origins == sorted(set(origins)) and origins[-1] < refused["request"]
                    < status("capacity_first_working", origins[0], "working")
                    < status("capacity_last_working", origins[-1], "working") < summary["request"]
                    and refused["rpc_code"] is None and refused["capacity"] is True
                    and refused["retry"] is True and refused["tool_error"] is True
                    and refused["task_status"] is refused["task_sha256"] is None
                    and refused["text_only_result"] is True
                    and cases["capacity"]["client_task_sha256"] is None
                    and cases["capacity"]["gateway"]["capacity"] is True
                    and cases["capacity"]["gateway"]["retry"] is True
                    and cases["capacity"]["usable_result"] is True
                    and summary["rpc_code"] is None and summary["tool_error"] is True
                    and summary["summary_unavailable"] is True and summary["capacity"] is False
                    and summary["task_status"] is summary["task_sha256"] is None
                    and cases["summary_at_capacity"]["client_task_sha256"] is None
                    and cases["summary_at_capacity"]["gateway"]["summary_unavailable"] is True,
                    "tasks_pmcp_capacity")
            continue
        active = admission("active_start")
        cancel = status("active_cancel", active, "cancelled", "tasks/cancel")
        before = status("active_before_release", active, "cancelled")
        drained = result("active_result", active, "cancelled")
        active_terminal = status("active_terminal", active, "cancelled")
        next_task = admission("readmitted_start")
        second = result("readmitted_result", next_task, "completed")
        last = status("readmitted_terminal", next_task, "completed")
        require(active < cancel < before < drained < active_terminal < next_task < second < last,
                "tasks_pmcp_readmission")
        terminal_cancel = cases["terminal_cancel"]
        require(terminal_cancel["disposition"] == "local"
                and terminal_cancel["client_task_sha256"] == admission_ids[next_task]
                and terminal_cancel["gateway"]["task_status"] == "completed",
                "tasks_pmcp_terminal_cancel_identity")
        if label == "gated":
            failed = admission("failed_start")
            fault = result("failed_result", failed, "failed", error=True)
            terminal = status("failed_terminal", failed, "failed")
            safe_origin = admission("safe_fault_start")
            settled = status("safe_fault_settled", safe_origin, "failed")
            safe_reply = forwarded(cases, "safe_fault_result", "tasks/result", origin=safe_origin)
            safe_proof = cases["safe_fault_result"]
            require(
                terminal < safe_origin < settled < safe_reply["request"]
                and safe_proof["events"][0]["task_sha256"] == admission_ids[safe_origin]
                and len(safe_proof["events"]) == 2
                and safe_reply["rpc_code"] == -32602 and safe_reply["result_present"] is False
                and safe_reply["safe_fault_sha256"] == _TASKS_SAFE_FAULT_SHA256
                and safe_proof["gateway_safe_message"] is True and safe_proof["usable_result"] is False,
                "tasks_pmcp_settled_safe_fault",
            )
            raced = admission("race_start")
            race_request, race_completion, denied = cases["race_cancel"]["events"]
            recovered = result("race_result", raced, "completed")
            final = status("race_terminal", raced, "completed")
            require(last < failed < fault < terminal < safe_reply["request"] < raced < denied["request"] < recovered < final
                    and race_request["task_origin"] == race_completion["task_origin"] == raced
                    and race_request["task_sha256"] == admission_ids[raced]
                    and denied["rpc_code"] == -32602 and denied["terminal_cancel_refused"] is True
                    and cases["race_cancel"]["usable_result"] is False, "tasks_pmcp_race")
        require(cases["readmission_storage"] == dict.fromkeys({
            "writer_held_after_cancel", "fence_reacquired", "ready_before_readmission",
            "generation_changed", "distinct_scoped_result",
        }, True), "tasks_pmcp_storage")
    return receipt


def tasks_observation_receipt(manifest_path: Path, report: dict, suite_path: Path) -> dict:
    """Project validated input observations with their exact run and suite identity."""
    return {
        "schema": "mcp_protocol_tasks_observations.v3",
        "binding": report["binding"],
        "manifest_sha256": digest(manifest_path),
        "suite_sha256": digest(suite_path),
        "observations": report["observations"],
    }


# The selectors are fixture variants. Several variants can witness the same
# WIRE outcome without needing to extend the frozen outcome vocabulary.
_TASK_WIRE = "tests/test_mcp2_stdio_wire.py::"
_TASK_RESULTS = "tests/test_mcp_task_result_contract.py::"
_TASK_SUMMARY = "write_summaries"
_TASKS_OBSERVATION_CROSSWALK = {
    _TASK_RACE_PREFIX + "test_ttl_crossing_drain_without_parked_readers[no-readers]":
        ("registry", "task", "draining", ("registry_clock",)),
    _TASK_RACE_PREFIX + "test_ttl_crossing_drain_without_parked_readers[polling-only]":
        ("registry", "task", "poll_after_settlement", ("registry_clock",)),
    _TASK_RACE_PREFIX + "test_both_reader_orders_hold_pins_until_copy":
        ("tasks/result", "task", "waiter_retrieval", ("registry_clock",)),
    _TASK_WRITER_PREFIX + "[waiting-writer]": ("reindex", "task", "checkpoint_owner", ()),
    _TASK_WRITER_PREFIX + "[late-finalizer]": ("reindex", "task", "checkpoint_owner", ()),
    _TASK_CLEANUP_NODE: ("reindex", "task_result", "worker_error", ("Path.unlink",)),
    _TASK_SUMMARY_COUNTER_NODE:
        (_TASK_SUMMARY, "task_result", "zero_work", ("ComprehensiveChunkWriter.summarize_file_chunks",)),
    **{
        f"{_TASK_SUMMARY_PREFIX}[{variant}]": (
            _TASK_SUMMARY, "task_result", outcome,
            ("stdio_runner.tool_handlers.handle_write_summaries", "FileBatchSummarizer._call_batch_api",
             "FileBatchSummarizer._persist_summary"),
        )
        for variant, outcome in {
            "commit-during-drain": "cancelled",
            "rollback-during-drain": "cancelled",
            "identical-keys": "cancelled",
            "writer-busy": "writer_busy",
            "rebuild-fenced": "rebuild_in_progress",
            "zero-work": "zero_work",
        }.items()
    },
    **{
        f"{_TASK_SUMMARY_PAIR_PREFIX}[{variant}]": (_TASK_SUMMARY, "task_result", outcome, (seam,))
        for variant, outcome, seam in (
            ("sqlite-locked", "worker_error", "ComprehensiveChunkWriter.can_summarize"),
            ("writer-busy", "writer_busy", "ComprehensiveChunkWriter.process_scope"),
            ("rebuild-fenced", "rebuild_in_progress", "ComprehensiveChunkWriter.process_scope"),
        )
    },
}

_TASKS_PMCP_CROSSWALK = {
    "open": {
        "active_cancel": ("tasks/cancel", "task", "cancel_accepted"),
        "active_result": ("reindex", "task_result", "cancelled"),
        "readmitted_result": ("reindex", "task", "readmitted"),
    },
    "gated": {
        "locked": ("tasks/list", "task", "handshake_required"),
        "still_locked": ("tasks/list", "task", "handshake_required"),
        "locked_unknown_get": ("tasks/get", "task", "handshake_required"),
        "locked_unknown_result": ("tasks/result", "task", "handshake_required"),
        "active_result": ("reindex", "task_result", "cancelled"),
        "readmitted_result": ("reindex", "task", "readmitted"),
        "terminal_cancel": ("tasks/cancel", "task", "cancel_late"),
        "failed_result": ("reindex", "task_result", "worker_error"),
        "forbidden_task": ("list_plugins", "task", "forbidden_mode"),
        "active_before_release": ("tasks/get", "task", "success"),
        "readmitted_start": ("reindex", "task", "success"),
        "safe_fault_settled": ("tasks/get", "task", "poll_after_settlement"),
        "safe_fault_result": ("tasks/result", "task", "safe_error"),
        "invalid_cursor": ("tasks/list", "task", "invalid_cursor"),
        "unknown_get": ("tasks/get", "task", "invalid_id"),
        "unknown_result": ("tasks/result", "task", "invalid_id"),
        "unknown_cancel": ("tasks/cancel", "task", "invalid_id"),
        **{
            f"forbidden_{tool}": (tool, "task", "forbidden_mode")
            for tool in ("get_status", "handshake", "search_code", "summarize_sample", "symbol_lookup")
        },
    },
    "capacity": {
        "capacity": ("reindex", "task", "capacity"),
    },
}

_TASKS_RAW_CROSSWALK = {
    _TASK_WIRE + "test_task_lifecycle_matches_the_v1_sdk_runtime": (
        ("tasks/list", "task", "success", "2025-11-25", "stdio_runner.call_tool"),
        ("tasks/cancel", "task", "cancel_repeat", "2025-11-25", "stdio_runner.call_tool"),
    ),
    _TASK_WIRE + "test_concurrent_task_results_for_one_task_are_all_answered": (
        ("tasks/result", "task", "waiter_retrieval", "2025-11-25", "stdio_runner.call_tool"),
    ),
    **{
        _TASK_WIRE + f"test_reindex_mutation_failure_matches_ordinary_wire_result[{variant}]": (
            ("reindex", "task_result", "worker_error", "2025-11-25", component),
        )
        for variant, component in (
            ("busy", "lock_registry.acquire"),
            ("file", "dispatcher.index_file"),
            ("directory", "dispatcher.index_directory"),
        )
    },
    _TASK_RESULTS + "test_task_rpc_gate_precedes_registry_and_forbidden_mode_precedes_setup": (
        ("tasks/cancel", "task", "handshake_required", "2025-11-25", "MCPTaskRegistry.request_cancellation"),
        ("tasks/cancel", "task", "invalid_id", "2025-11-25", "MCPTaskRegistry.request_cancellation"),
        ("list_plugins", "task", "forbidden_mode", "2025-11-25", "HandshakeGate.verify"),
    ),
}


_TASKS_GATE_FIXTURE = (
    _TASK_RESULTS + "test_task_rpc_gate_precedes_registry_and_forbidden_mode_precedes_setup"
)
_TASKS_BUSY_PAIR = _TASK_WIRE + "test_reindex_mutation_failure_matches_ordinary_wire_result[busy]"
_TASKS_UNCHANGED_WORKER = (
    "tests/test_mcptasks_reindex.py::test_file_task_preserves_failure_and_unchanged_result[unchanged]"
)
_TASKS_EXPIRY_RECEIPT = "task-expiry-wire.json"

_TASKS_SAFE_VARIANTS = ("object", "array", "false", "zero", "string", "absent", "explicit-null")
_TASKS_SAFE_WIRE = _TASK_RESULTS + "test_safe_error_retrieval_preserves_ordinary_wire_data"
_TASKS_REVERSE_WIRE = _TASK_RESULTS + "test_same_tool_safe_errors_retrieve_in_reverse_order"
_TASKS_DIRECTORY_PAIR = _TASKS_BUSY_PAIR.replace("[busy]", "[directory]")
_TASKS_LOCKED_PAIR = _TASK_SUMMARY_PAIR_PREFIX + "[sqlite-locked]"
_TASKS_EXPIRY_FIXTURE = "installed_r4/controlled_clock_expiry"
_TASKS_EXPIRY_COMPONENTS = (
    "registry_clock", "HandshakeGate(secret=\"\")", "handle_reindex (deterministic worker)",
    "dispatcher=object()", "sqlite_store=None", "initialization_error=None",
)
_TASKS_EXPIRY_TIER = {
    "source": "local implementer capture, not hosted",
    "registry_bounds_ms": {"min": 1000, "max": 5000},
    "shipped_min_ttl_ms": 60000,
    "scope": "correlated retrieval at 999 ms and 1000 ms; shipped floor and clamp remain registry evidence",
    "collector_sha256": "f298b139d45ea0117cf7cc2035038e3dfd0b76c9fe15d39acf6ef91675559330",
    "helper_revision": "cb3436b130a93ffa17b5bc546627367582930f21",
    "helpers": ["tests.test_mcp2_stdio_wire._connected", "tests.test_mcp_task_registry_settlement.Clock",
                "tests.test_mcp_task_result_contract.assert_rpc_error"],
    "unsealed_capture": "2026-12-03T13:05:32Z (task-expiry-final.json)",
    "coordinator_reproduction": "2026-12-03T13:14:56Z (fresh-expiry.json)",
}


def verify_tasks_final_expiry(root: Path, manifest: dict, expected_digest: str) -> dict:
    """Require the ledger-bound expiry receipt before final projection or verification."""
    path = root / _TASKS_EXPIRY_RECEIPT
    require(path.is_file(), "tasks_expiry_missing")
    require(is_digest(expected_digest) and digest(path) == expected_digest, "tasks_expiry_digest")
    return verify_tasks_expiry(load(path), manifest)


def verify_tasks_expiry(proof: dict, manifest: dict) -> dict:
    """Check the normalized wire trace from the separately dated installed fixture."""
    keys(proof, {"schema", "fixture", "recorded_at", "wheel_sha256", "installed_runtime_files",
                 "mcp", "mcp_types", "protocol", "ttl_ms", "trace"}, "tasks_expiry")
    require(proof["schema"] == "mcp_protocol_tasks_expiry_wire.v1"
            and proof["fixture"] == _TASKS_EXPIRY_FIXTURE
            and proof["wheel_sha256"] == manifest["wheel_sha256"]
            and proof["installed_runtime_files"] == 432
            and proof["mcp"] == proof["mcp_types"] == "2.3.0"
            and proof["protocol"] == "2025-11-25" and proof["ttl_ms"] == 1000
            and type(proof["recorded_at"]) is str
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", proof["recorded_at"])
            and type(proof["trace"]) is list and len(proof["trace"]) == 3
            and all(type(row) is dict for row in proof["trace"]), "tasks_expiry")
    admission, retained, expired = proof["trace"]
    identity = admission.get("task_sha256")
    require(is_digest(identity) and admission == {
        "method": "tools/call", "request": 2, "response": 2,
        "task_sha256": identity, "status": "working",
    }, "tasks_expiry")
    for row, request, clock, result in ((retained, 3, 999, True), (expired, 4, 1000, False)):
        require(
            row == {"method": "tasks/result", "request": request, "response": request,
                    "task_sha256": identity, "clock_ms": clock,
                    "related_task_sha256": identity if result else None,
                    "rpc_code": None if result else -32602, "result_present": result}
            and row["result_present"] is result, "tasks_expiry",
        )
    return proof


def tasks_case_index(manifest: dict, reports: dict, pmcp: dict, root: Path, frozen: list, *, expiry: dict | None = None) -> list[dict]:
    """Join each scenario to its admitted outcome and verified witnesses."""
    rows = []

    def add(outcome_key: tuple, fixture: str, protocol: str | None, kind: str,
            receipt: str, witnesses: dict, components: tuple = (),
            observation: dict | None = None, committed: int | None = None) -> None:
        operation, mode, outcome = outcome_key
        contract = outcome_contract("TASKS", operation, mode, outcome)
        require(kind in EVIDENCE_KINDS, "tasks_index_kind")
        parity = []
        if mode == "task_result" and fixture != _TASK_SUMMARY_COUNTER_NODE:
            if outcome_contract("TOOLS", operation, "sync", outcome)["criterion"]:
                target = outcome_id("TOOLS", operation, "sync", outcome)
                targets = {target}
                if operation == "write_summaries":
                    lock_case = {"writer_busy": "busy_lock", "rebuild_in_progress": "rebuild_lock"}
                    if outcome in lock_case:
                        require(committed in {0, 1}, "tasks_index_parity")
                        targets = {f"tools.write_summaries.sync.{lock_case[outcome]}_{committed}"}
                parity = [
                    {field: row[field] for field in ("case_id", "fixture", "protocol")}
                    for row in frozen if row["case_id"] in targets
                    and (outcome != "dispatch_error" or row["protocol"] == protocol)
                ]
        if mode == "task_result" and not parity:
            if operation == "write_summaries" and fixture.startswith(_TASK_SUMMARY_PREFIX) and observation is None:
                observation = {"scope": "task_storage", "ordinary_witness": None}
            if observation is None:
                observation = {"scope": "retrieval", "ordinary_witness": None}
            observation["frozen_parity"] = (
                "paired_ordinary_only"
                if operation == "write_summaries" and observation.get("ordinary_witness")
                else "no_matching_frozen_case"
            )
        if outcome == "worker_error" and fixture in {_TASKS_DIRECTORY_PAIR, _TASKS_LOCKED_PAIR}:
            observation["frozen_parity"] = {"projection_case_id": f"TASKS.{operation}.task_result.dispatch_error",
                                            "fixture": fixture}
        rows.append({
            "case_id": outcome_id("TASKS", operation, mode, outcome) if contract["criterion"] else None,
            "criterion": contract["criterion"] or observation["criterion"],
            "source_revision": manifest["source_revision"],
            "fixture_variant": fixture,
            "protocol": protocol,
            "evidence_kind": kind,
            "injected_components": list(components),
            "receipt": receipt,
            "receipt_sha256": digest(root / receipt),
            "witness_ids": witnesses,
            "tools_parity": parity,
            "observation": observation,
        })

    for name in TASKS_OBSERVATIONS:
        for node, observed in sorted(reports[name]["observations"].items()):
            if node in _TASK_SUMMARY_BUDGET_CASES:
                payload = observed["routes"]["task"]["payload"]
                outcome = "partial_commit" if payload["summary_missing_chunks"] else "success"
                add(("write_summaries", "task_result", outcome),
                    node, "2025-11-25", "injected_handler", f"{name}.json",
                    {"observation": node},
                    ("stdio_runner._lazy_summarizer", "ComprehensiveChunkWriter.can_summarize",
                     "FileBatchSummarizer._get_model_name", "FileBatchSummarizer._call_batch_api",
                     "FileBatchSummarizer._recover_with_profile_or_topological",
                     "Settings.get_profile_summarization_config", "stdio_runner._gate (open HandshakeGate)"),
                    {"scope": "paired_routes", "ordinary_witness": node, "observers": {
                        "wire_client": ["routes.ordinary.request_ids", "routes.task.request_ids",
                                        "routes.ordinary.payload", "routes.task.payload",
                                        "related_task", "terminal"],
                        "injected_handler": ["routes.*.attempts"],
                        "independent_storage": ["routes.*.before", "routes.*.after"],
                    }})
                continue
            operation, mode, outcome, components = _TASKS_OBSERVATION_CROSSWALK[node]
            protocol = None if name == "task-races" else "2025-11-25"
            observation = None
            if node.endswith("[no-readers]"):
                observation = {"scope": "registry", "outcome": "draining", "criterion": "EC-TASKS-2"}
            if node.endswith("[polling-only]"):
                observation = {
                    "scope": "registry", "outcome": "poll_after_settlement", "criterion": "EC-TASKS-2",
                    "observers": {"marker": "TaskRuntime._get_task_result", "status": "MCPTaskRegistry.get_task"},
                }
            if outcome == "checkpoint_owner":
                protocol = None
                components = ("run_reindex_task",)
            if node.startswith(_TASK_SUMMARY_PREFIX):
                observation = {"scope": "task_storage", "ordinary_witness": None}
            if node == _TASK_SUMMARY_COUNTER_NODE or node.startswith(_TASK_SUMMARY_PAIR_PREFIX):
                observation = {"scope": "paired_routes", "ordinary_witness": node}
            add((operation, mode, outcome), node, protocol,
                "injected_handler" if components and outcome != "checkpoint_owner" else "independent_storage",
                f"{name}.json", observed.get("observation_ids", {"schedule": node}),
                components, observation, committed=observed.get("committed"))
            if node == _TASKS_LOCKED_PAIR:
                add((_TASK_SUMMARY, "task_result", "dispatch_error"), node, protocol,
                    "injected_handler", f"{name}-pytest.json", {"wire": node}, components,
                    {"scope": "paired_routes", "ordinary_witness": {
                        "fixture": node, "method": "tools/call", "mode": "ordinary",
                        "request": observed["request_ids"][0],
                    }})

    def pmcp_witnesses(session: str, case: str) -> dict:
        proof = pmcp["sessions"][session]["correlation"][case]
        witnesses = {"gateway": f"{session}/gateway/{proof['gateway_request']}"}
        for ordinal, event in enumerate(event for event in proof["events"] if event["event"] == "ingress"):
            witnesses[f"backend_{ordinal}"] = f"{session}/backend/{event['request']}"
        return witnesses

    local_controls = {
        "forbidden_task": ("tools/call", "forbidden_list_plugins"),
        "terminal_cancel": ("tasks/cancel", "completion_first_cancel"),
        "unknown_cancel": ("tasks/cancel", "invalid_cancel"),
        "locked_unknown_cancel": ("tasks/cancel", "locked_cancel"),
        **{f"forbidden_{tool}": ("tools/call", f"forbidden_{tool}")
           for tool in ("get_status", "handshake", "search_code", "summarize_sample", "symbol_lookup")},
    }
    for session, cases in _TASKS_PMCP_CROSSWALK.items():
        for case, outcome_key in cases.items():
            components = ("reindex_worker",) if case.startswith("safe_fault_") else ()
            witnesses = pmcp_witnesses(session, case)
            if case == "readmitted_result":
                witnesses.update({
                    f"admission_{role}": value
                    for role, value in pmcp_witnesses(session, "readmitted_start").items()
                })
            proof = pmcp["sessions"][session]["correlation"][case]
            if proof["disposition"] == "local":
                method, control = local_controls[case]
                selector = f"{session}/direct_task_controls/{control}"
                require(control in pmcp["sessions"][session]["direct_task_controls"], "tasks_index_scope")
                witnesses["linked_direct_control"] = selector
                add(("pmcp", "task", "local"), f"{session}/{case}", None, "pmcp_consumer",
                    "pmcp-after-tasks.json", witnesses, observation={
                        "scope": "pmcp_local", "method": method, "disposition": "local",
                        "criterion": outcome_contract("TASKS", *outcome_key)["criterion"],
                        **({"tool": control.removeprefix("forbidden_")} if method == "tools/call" else {}),
                    })
                continue
            comparator = None
            if case == "failed_result":
                paired = pmcp["sessions"]["gated"]["paired_file_failure"]
                comparator = {"scope": "retrieval", "ordinary_witness": {
                    "fixture": "gated/paired_file_failure", "method": "tools/call",
                    "mode": "ordinary", "request": paired["requests"][0],
                }}
            add(outcome_key, f"{session}/{case}", "2025-11-25", "pmcp_consumer",
                "pmcp-after-tasks.json", witnesses, components, comparator)
            if case == "readmitted_result":
                add(("reindex", "task_result", "success"), f"{session}/{case}", "2025-11-25",
                    "pmcp_consumer", "pmcp-after-tasks.json", witnesses)

    for session in ("open", "gated"):
        for case in ("active_result", "readmitted_result"):
            add(("tasks/result", "task", "success"), f"{session}/{case}", "2025-11-25",
                "pmcp_consumer", "pmcp-after-tasks.json", pmcp_witnesses(session, case))

    budget_node = sorted(_TASK_SUMMARY_BUDGET_CASES)[0]
    add(("write_summaries", "task", "success"), budget_node, "2025-11-25",
        "injected_handler", "legacy-storage.json", {"wire_admission": f"{budget_node}#routes.task.request_ids[0]"},
        ("stdio_runner._lazy_summarizer", "ComprehensiveChunkWriter.can_summarize",
         "FileBatchSummarizer._get_model_name", "FileBatchSummarizer._call_batch_api",
         "FileBatchSummarizer._recover_with_profile_or_topological",
         "Settings.get_profile_summarization_config", "stdio_runner._gate (open HandshakeGate)"),
        {"scope": "admission", "request_field": "routes.task.request_ids[0]"})

    for case, denied_case in {"wrong_secret": "still_locked", "authorized": "locked"}.items():
        proof = pmcp["sessions"]["gated"]["correlation"][case]
        ingress, egress = proof["events"]
        require(ingress["tool"] == "handshake", "tasks_index_scope")
        add(("handshake", "sync", "success"), f"gated/{case}", "2025-11-25", "pmcp_consumer",
            "pmcp-after-tasks.json", {
                **pmcp_witnesses("gated", case),
                "linked_gate_witness": pmcp_witnesses("gated", denied_case)["backend_0"],
            }, observation={
                "scope": "backend", "method": ingress["method"], "tool": ingress["tool"],
                "disposition": proof["disposition"], "is_error": egress["tool_error"],
                "criterion": "EC-TASKS-5",
            })
    add(("pmcp", "task", "local"), "gated/locked_unknown_cancel", None, "pmcp_consumer",
        "pmcp-after-tasks.json", {
            **pmcp_witnesses("gated", "locked_unknown_cancel"),
            "linked_direct_control": "gated/direct_task_controls/locked_cancel",
            "linked_gate_witness": pmcp_witnesses("gated", "locked")["backend_0"],
        }, observation={
            "scope": "pmcp_local", "method": "tasks/cancel", "disposition": "local",
            "criterion": "EC-TASKS-5",
        })
    gated = pmcp["sessions"]["gated"]["correlation"]
    late = any(event.get("terminal_cancel_refused") for event in gated["race_cancel"]["events"])
    add(("tasks/cancel", "task", "cancel_late" if late else "cancel_accepted"),
        "gated/race_cancel", "2025-11-25", "pmcp_consumer", "pmcp-after-tasks.json",
        pmcp_witnesses("gated", "race_cancel"))
    settled = gated["race_result"]["gateway"]["task_status"]
    require(settled in {"completed", "cancelled"}, "tasks_index_race")
    add(("reindex", "task_result", "success" if settled == "completed" else "cancelled"),
        "gated/race_result", "2025-11-25", "pmcp_consumer", "pmcp-after-tasks.json",
        pmcp_witnesses("gated", "race_result"))
    ingress, egress = pmcp["sessions"]["capacity"]["correlation"]["summary_at_capacity"]["events"]
    require(ingress["method"] == "tools/call" and ingress["task_mode"] is True
            and egress["summary_unavailable"] is True and egress["tool_error"] is True
            and egress["task_sha256"] is None and egress["related_task_sha256"] is None
            and egress["task_status"] is None, "tasks_index_admission")
    add(("write_summaries", "task", "backend_unavailable"), "capacity/summary_at_capacity",
        "2025-11-25", "pmcp_consumer", "pmcp-after-tasks.json",
        pmcp_witnesses("capacity", "summary_at_capacity"), observation={
            "scope": "admission", "method": ingress["method"], "tool": ingress["tool"],
            "mode": "task", "outcome": "backend_unavailable", "envelope": "tool_result",
            "is_error": True, "task_identity": None, "criterion": "EC-TASKS-4",
        })

    paired = pmcp["sessions"]["gated"]["paired_file_failure"]
    ordinary, admission, retrieval, terminal = paired["requests"]
    fixture = "gated/paired_file_failure"
    add(("reindex", "task_result", "worker_error"), fixture, "2025-11-25",
        "packaged_stdio", "pmcp-after-tasks.json", {
            role: f"{fixture}/{request}" for role, request in (
                ("ordinary", ordinary), ("admission", admission),
                ("retrieval", retrieval), ("terminal", terminal),
            )
        }, observation={"scope": "paired_routes", "ordinary_witness": {
            "fixture": fixture, "method": "tools/call", "mode": "ordinary", "request": ordinary,
        }})

    for session, record in pmcp["sessions"].items():
        for case in record["direct_task_controls"]:
            category, _, operation = case.partition("_")
            if category == "forbidden":
                outcome_key = (operation, "task", "forbidden_mode")
            elif case == "completion_first_cancel":
                outcome_key = ("tasks/cancel", "task", "cancel_late")
            else:
                outcome = {
                    "invalid": "invalid_cursor" if operation == "list" else "invalid_id",
                    "july": "unknown_method",
                    "locked": "handshake_required",
                }[category]
                outcome_key = (f"tasks/{operation}", "task", outcome)
            selector = f"{session}/direct_task_controls/{case}"
            add(outcome_key, selector, "2026-07-28" if category == "july" else "2025-11-25",
                "packaged_stdio", "pmcp-after-tasks.json", {"direct_backend": selector})

    require(_TASKS_UNCHANGED_WORKER in reports["legacy-storage"]["cases"], "tasks_index_raw_witness")
    raw_cases = reports["task-races"]["cases"]
    for node, outcomes in _TASKS_RAW_CROSSWALK.items():
        require(node in raw_cases, "tasks_index_raw_witness")
        for operation, mode, outcome, protocol, component in outcomes:
            paired = operation == "reindex" and outcome == "worker_error"
            add((operation, mode, outcome), node, protocol, "injected_handler",
                "task-races-pytest.json", {"wire": node}, (component,),
                {"scope": "paired_routes", "ordinary_witness": {
                    "fixture": node, "method": "tools/call", "mode": "ordinary",
                }} if paired else None)
    add(("tasks/list", "task", "success"), _TASKS_GATE_FIXTURE, "2025-11-25",
        "injected_handler", "task-races-pytest.json", {"wire": _TASKS_GATE_FIXTURE},
        ("HandshakeGate", "MCPTaskRegistry (preseeded, page size 1)"),
        {"valid_cursor": "known", "exhausted_cursor": "next"})
    for node in sorted(raw_cases):
        if "::test_safe_error_retrieval_preserves_ordinary_wire_data[" in node:
            add(("tasks/result", "task", "safe_error"), node, "2025-11-25",
                "injected_handler", "task-races-pytest.json", {"wire": node},
                ("ErrorData", "reindex_worker"))
    # The same-tool interleave is a distinct signed arm, beyond the data variants.
    require(_TASKS_REVERSE_WIRE in raw_cases, "tasks_index_raw_witness")
    add(("tasks/result", "task", "safe_error"), _TASKS_REVERSE_WIRE, "2025-11-25",
        "injected_handler", "task-races-pytest.json", {"wire": _TASKS_REVERSE_WIRE},
        ("HandshakeGate (open)", "dispatcher=object()", "initialization_error=None", "handle_reindex"),
        {"scope": "reverse_interleave", "tool": "reindex",
         "retrieval_order": ["second", "first"], "identity_source": "params.taskId",
         "presented_related_task": "other task"})
    registry_expiry = _TASK_RACE_PREFIX + "test_advertised_deadline_and_settlement_expiry[expiry]"
    require(registry_expiry in raw_cases, "tasks_index_raw_witness")
    add(("registry", "task", "expired"), registry_expiry, None, "injected_handler",
        "task-races-pytest.json", {"schedule": registry_expiry}, ("registry_clock",),
        {"scope": "registry", "outcome": "expired", "criterion": "EC-TASKS-2"})
    add(("reindex", "task_result", "dispatch_error"), _TASKS_DIRECTORY_PAIR, "2025-11-25",
        "injected_handler", "task-races-pytest.json", {"wire": _TASKS_DIRECTORY_PAIR},
        ("dispatcher.index_directory",), {"scope": "paired_routes", "ordinary_witness": {
            "fixture": _TASKS_DIRECTORY_PAIR, "method": "tools/call", "mode": "ordinary",
            "request": 2,
        }})
    if expiry is not None:
        add(("tasks/result", "task", "expired"), expiry["fixture"], "2025-11-25",
            "injected_handler", _TASKS_EXPIRY_RECEIPT, {"wire": expiry["fixture"]},
            _TASKS_EXPIRY_COMPONENTS, _TASKS_EXPIRY_TIER)
    return sorted(rows, key=lambda row: (row["case_id"] or "", row["fixture_variant"]))


@dataclass(frozen=True)
class TaskIndexRequirement:
    criterion: str
    case_id: str | None
    scope: str
    outcome: str | None = None
    reason: str | None = None
    fixture: str | None = None
    evidence_kind: str | None = None
    receipt: str | None = None
    storage_roles: tuple[str, ...] = ()
    parity: str | None = None


# Classifications for signed outcomes without a retrieval witness. References
# identify evidence for the classification, never parity for the missing result.
_TASK_INDEX_EXCLUSIONS = {
    ("reindex", "task_result", "zero_work"): (
        "evidence_gap", "Retrieval evidence gap. The unchanged direct worker returns zero indexed "
        "and mutation_performed=false (shape_only_no_task_retrieval).", _TASKS_UNCHANGED_WORKER),
    **{
        ("reindex", "task_result", outcome): (
            "unreachable", "The canonical lock routes file scope to reindex_failed and directory "
            "scope to Tool execution failed: reindex (task_reindex.py:319–331).",
            _TASKS_BUSY_PAIR)
        for outcome in ("writer_busy", "rebuild_in_progress")
    },
    ("write_summaries", "task_result", "backend_unavailable"): (
        "unreachable", "can_summarize refuses before task admission (tool_handlers.py:1637).",
        "capacity/summary_at_capacity"),
    ("write_summaries", "task", "capacity"): (
        "evidence_gap", "A configured writer can reach TaskRuntime.run_task capacity "
        "(tool_handlers.py:1686; task_runtime.py:325–330). The packaged summary availability "
        "refusal precedes admission (gateway 277/backend 266). Reindex gateway 274/backend 263 "
        "and the local injected-availability probe are shared-runtime comparators.",
        "capacity/capacity"),
    ("reindex", "task_result", "scope_refusal"): (
        "evidence_gap", "Whole-repository task scope, path and selected-repository/readiness "
        "guards refuse before admission. A path race can reach post-admission "
        "path_outside_selected_repository (task_reindex.py:181–191).", None),
    ("write_summaries", "task_result", "scope_refusal"): (
        "unreachable", "The path guard refuses before summary task admission.", None),
    ("write_summaries", "task_result", "index_unavailable"): (
        "unreachable", "Repository readiness and resolution refusals precede summary task admission.", None),
}


def tasks_index_requirements(*, expiry_present: bool) -> tuple[TaskIndexRequirement, ...]:
    """Enumerate frozen WIRE outcomes independently of index producers."""
    inventory = [
        (method, "task", outcome)
        for method, outcomes in sorted(_TASK_METHOD_OUTCOMES.items())
        for outcome in sorted(outcomes)
    ]
    inventory.extend(
        (tool, "task", "forbidden_mode")
        for tool in sorted(_TOOL_SPECIFIC_OUTCOMES.keys() - _TASK_TOOLS)
    )
    for tool in sorted(_TASK_TOOLS):
        inventory.extend((tool, "task", outcome) for outcome in ("success", "capacity", "draining", "readmitted"))
        inventory.extend(
            (tool, "task_result", outcome)
            for outcome in sorted((_TOOL_SPECIFIC_OUTCOMES[tool] | _SHARED_TOOL_OUTCOMES)
                                  - {"handshake_required", "initialization_error", "invalid_input"})
        )
    inventory.append(("reindex", "task", "checkpoint_owner"))
    requirements = []
    for operation, mode, outcome in inventory:
        key = operation, mode, outcome
        scope, reason, witness = _TASK_INDEX_EXCLUSIONS.get(key, ("wire", None, None))
        criterion = outcome_contract("TASKS", *key)["criterion"]
        case_id = outcome_id("TASKS", *key)
        if outcome == "checkpoint_owner":
            scope = "direct_worker"
        elif outcome == "draining":
            scope, case_id = "registry", None
        elif key == ("write_summaries", "task", "readmitted"):
            scope, reason = "evidence_gap", "No qualified summary readmission witness."
        elif outcome == "expired" and not expiry_present:
            scope, reason = "evidence_gap", "A separately bound correlated expiry receipt is required."
        requirement = TaskIndexRequirement(criterion, case_id, scope,
                                           outcome if case_id is None else None, reason, witness)
        if requirement not in requirements:
            requirements.append(requirement)
    requirements.extend(
        TaskIndexRequirement("EC-TASKS-3", "TASKS.reindex.task_result.worker_error",
                             "wire", fixture=_TASKS_BUSY_PAIR.replace("[busy]", f"[{variant}]"))
        for variant in ("busy", "file", "directory")
    )
    requirements.extend((
        TaskIndexRequirement("EC-TASKS-2", "TASKS.tasks/list.task.success", "wire",
                             fixture=_TASK_WIRE + "test_task_lifecycle_matches_the_v1_sdk_runtime"),
        TaskIndexRequirement("EC-TASKS-2", None, "registry", "expired"),
        TaskIndexRequirement("EC-TASKS-2", None, "registry", "poll_after_settlement"),
        TaskIndexRequirement("EC-TASKS-4", None, "admission", "backend_unavailable"),
        TaskIndexRequirement("EC-TASKS-4", None, "pmcp_local", fixture="gated/forbidden_task"),
        TaskIndexRequirement("EC-TASKS-2", "TASKS.tasks/list.task.success", "wire",
                             fixture=_TASKS_GATE_FIXTURE),
    ))
    # Keep the original control taxonomy in historical mode. The final seal
    # adds fixture-bound requirements along with the mandatory expiry witness.
    if not expiry_present:
        return tuple(requirements)
    requirements.extend(
        TaskIndexRequirement("EC-TASKS-6", "TASKS.tasks/result.task.safe_error", "wire",
                             fixture=node, evidence_kind="injected_handler",
                             receipt="task-races-pytest.json")
        for node in (*[f"{_TASKS_SAFE_WIRE}[{variant}]" for variant in _TASKS_SAFE_VARIANTS],
                     _TASKS_REVERSE_WIRE)
    )
    requirements.append(TaskIndexRequirement(
        "EC-TASKS-6", "TASKS.tasks/result.task.safe_error", "wire",
        fixture="gated/safe_fault_result", evidence_kind="pmcp_consumer",
        receipt="pmcp-after-tasks.json",
    ))
    storage_roles = ("contender", "reader", "retrieval", "writer")
    requirements.extend(
        TaskIndexRequirement("EC-TASKS-7", "TASKS.reindex.task.checkpoint_owner",
                             "direct_worker", fixture=f"{_TASK_WRITER_PREFIX}[{variant}]",
                             evidence_kind="independent_storage", receipt="legacy-storage.json",
                             storage_roles=storage_roles)
        for variant in ("waiting-writer", "late-finalizer")
    )
    requirements.extend(
        TaskIndexRequirement("EC-TASKS-3", f"TASKS.write_summaries.task_result.{outcome}",
                             "task_storage", fixture=f"{_TASK_SUMMARY_PREFIX}[{variant}]",
                             evidence_kind="injected_handler", receipt="legacy-storage.json",
                             storage_roles=storage_roles, parity=f"tools.write_summaries.sync.{parity}")
        for variant, outcome, parity in (
            ("writer-busy", "writer_busy", "busy_lock_1"),
            ("rebuild-fenced", "rebuild_in_progress", "rebuild_lock_1"),
            ("zero-work", "zero_work", "zero_work"),
        )
    )
    requirements.append(TaskIndexRequirement(
        "EC-TASKS-2", "TASKS.tasks/result.task.expired", "wire",
        fixture=_TASKS_EXPIRY_FIXTURE, evidence_kind="injected_handler",
        receipt=_TASKS_EXPIRY_RECEIPT,
    ))
    return tuple(requirements)


def verify_tasks_index_semantics(
    rows: list[dict], pmcp: dict, frozen: list[dict], *, expiry_present: bool = False
) -> None:
    """Check the applicable inventory and high-risk attributions against receipts."""
    def unique(variant: str) -> dict:
        matches = [row for row in rows if row.get("fixture_variant") == variant]
        require(len(matches) == 1, "tasks_index_applicable")
        return matches[0]

    require(type(rows) is list and all(type(row) is dict for row in rows), "tasks_index_inventory")
    admission = unique("capacity/summary_at_capacity")
    request, reply = pmcp["sessions"]["capacity"]["correlation"]["summary_at_capacity"]["events"]
    require(
        admission.get("case_id") is None and not admission.get("tools_parity")
        and admission.get("observation") == {
            "scope": "admission", "method": "tools/call", "tool": "write_summaries",
            "mode": "task", "outcome": "backend_unavailable", "envelope": "tool_result",
            "is_error": True, "task_identity": None, "criterion": "EC-TASKS-4",
        }
        and request["method"] == "tools/call" and request["tool"] == "write_summaries"
        and request["task_mode"] is True and reply["rpc_code"] is None
        and reply["result_present"] is True and reply["summary_unavailable"] is True
        and reply["tool_error"] is True and reply["task_sha256"] is None
        and reply["related_task_sha256"] is None and reply["task_status"] is None,
        "tasks_index_admission",
    )

    cancel = unique("gated/race_cancel")
    result = unique("gated/race_result")
    trace = pmcp["sessions"]["gated"]["correlation"]
    cancel_reply = next(event for event in trace["race_cancel"]["events"] if event["event"] == "egress")
    result_events = [event for event in trace["race_result"]["events"] if event["event"] == "egress"]
    late = cancel_reply["rpc_code"] == -32602 and cancel_reply["terminal_cancel_refused"] is True
    accepted = cancel_reply["rpc_code"] is None and cancel_reply["task_status"] == "cancelled"
    terminal = result_events[-1]["task_status"]
    require(
        (late and terminal == "completed"
         and cancel.get("case_id") == "TASKS.tasks/cancel.task.cancel_late"
         and result.get("case_id") == "TASKS.reindex.task_result.success")
        or (accepted and terminal == "cancelled"
            and cancel.get("case_id") == "TASKS.tasks/cancel.task.cancel_accepted"
            and result.get("case_id") == "TASKS.reindex.task_result.cancelled"),
        "tasks_index_race",
    )
    require(result_events[0]["result_present"] is True and result_events[0]["rpc_code"] is None,
            "tasks_index_race")

    for requirement in tasks_index_requirements(expiry_present=expiry_present):
        matches = []
        for row in rows:
            observation = row.get("observation") or {}
            if row.get("case_id") != requirement.case_id:
                continue
            if row.get("criterion") != requirement.criterion:
                continue
            if requirement.fixture and row.get("fixture_variant") != requirement.fixture:
                continue
            if requirement.evidence_kind and (
                row.get("evidence_kind") != requirement.evidence_kind
                or row.get("receipt") != requirement.receipt
            ):
                continue
            witnesses = row.get("witness_ids") or {}
            if requirement.storage_roles and set(witnesses) != set(requirement.storage_roles):
                continue
            if requirement.receipt == "task-races-pytest.json" and witnesses != {"wire": requirement.fixture}:
                continue
            if requirement.parity and not any(
                link.get("case_id") == requirement.parity and link.get("protocol") == row.get("protocol")
                for link in row.get("tools_parity", ())
            ):
                continue
            if requirement.scope == "wire" and (
                row.get("protocol") == "2025-11-25" if requirement.evidence_kind
                else row.get("protocol") is not None
            ):
                matches.append(row)
            if requirement.scope == "direct_worker" and row.get("protocol") is None:
                matches.append(row)
            if (observation.get("scope"), observation.get("outcome")) == (
                requirement.scope, requirement.outcome
            ):
                matches.append(row)
        if requirement.scope not in {"evidence_gap", "unreachable"}:
            require(matches, "tasks_index_applicable")

    frozen_keys = {(row["case_id"], row["fixture"], row["protocol"]) for row in frozen}
    for row in rows:
        links = row.get("tools_parity")
        require(type(links) is list and all(
            type(link) is dict and set(link) == {"case_id", "fixture", "protocol"}
            and (link["case_id"], link["fixture"], link["protocol"]) in frozen_keys
            for link in links
        ), "tasks_index_parity")
        observation = row.get("observation") or {}
        if observation.get("scope") == "pmcp_local":
            session, case = row["fixture_variant"].split("/", 1)
            session_receipt = pmcp["sessions"][session]
            local = session_receipt["correlation"][case]
            control = row["witness_ids"]["linked_direct_control"]
            require(row.get("case_id") is None and row.get("protocol") is None
                    and local["disposition"] == "local" and not local["events"]
                    and control in {f"{session}/direct_task_controls/{name}"
                                    for name in session_receipt["direct_task_controls"]},
                    "tasks_index_scope")
        if row.get("case_id") == "TASKS.reindex.task.checkpoint_owner":
            require(row.get("protocol") is None
                    and row.get("injected_components") == ["run_reindex_task"],
                    "tasks_index_protocol")


def verify_tasks_index_rows(rows: list, expected: list, root: Path) -> None:
    """Check submitted WIRE rows and bind the role map to admitted receipts."""
    def key(row: dict) -> tuple:
        return row["case_id"] or "", row["fixture_variant"]

    require(type(rows) is list and all(type(row) is dict for row in rows),
            "tasks_index_inventory")
    require(all({"case_id", "fixture_variant"} <= row.keys() for row in rows),
            "tasks_index_inventory")
    for row in rows:
        case_id, variant = key(row)
        if not case_id:
            require(row["case_id"] is None and type(row.get("observation")) is dict,
                    "tasks_index_outcome")
            continue
        require(type(case_id) is str and case_id.count(".") == 3
                and type(variant) is str and bool(variant), "tasks_index_outcome")
        prefix, operation, mode, outcome = case_id.split(".")
        contract = outcome_contract("TASKS", operation, mode, outcome)
        require(prefix == "TASKS" and contract["criterion"], "tasks_index_outcome")
        require(row.get("criterion") == contract["criterion"], "tasks_index_criterion")
        require(row.get("evidence_kind") in EVIDENCE_KINDS, "tasks_index_kind")

    references = {key(row): row for row in expected}
    require(len(references) == len(expected) and [key(row) for row in rows] == sorted(references),
            "tasks_index_inventory")
    storage_ids = []
    for row in rows:
        reference = references[key(row)]
        keys(row, set(reference), "tasks_index_fields")
        require(row.get("criterion") == reference["criterion"], "tasks_index_criterion")
        require(row.get("protocol") == reference["protocol"], "tasks_index_protocol")
        require(row.get("evidence_kind") == reference["evidence_kind"]
                and row.get("injected_components") == reference["injected_components"],
                "tasks_index_kind")
        require(row.get("tools_parity") == reference["tools_parity"], "tasks_index_parity")
        require(row.get("observation") == reference["observation"], "tasks_index_scope")
        require(row.get("receipt") == reference["receipt"]
                and row.get("receipt_sha256") == digest(root / reference["receipt"])
                and row.get("source_revision") == reference["source_revision"],
                "tasks_index_receipt")
        witnesses = row.get("witness_ids")
        require(witnesses == reference["witness_ids"], "tasks_index_witness")
        if row["receipt"] == "legacy-storage.json":
            storage_ids.extend(witnesses.values())
    require(len(storage_ids) == len(set(storage_ids)), "tasks_index_witness")


def verify_tasks_run(
    manifest_path: Path, root: Path, *, project: bool = False, expiry_digest: str | None = None
) -> dict:
    manifest, upstream = admit_tasks_run(manifest_path, root)
    return verify_tasks_evidence(manifest_path, root, manifest, upstream, project=project,
                                 expiry_digest=expiry_digest)


def verify_cumulative_tools_rows(frozen: list[dict], rows: list[dict]) -> None:
    require(len(rows) == len(frozen), "tasks_matrix_coverage")
    for old, new in zip(frozen, rows, strict=True):
        expected = old
        if old["case_id"] in TASKS_FORBIDDEN_ROWS:
            expected = {**old, "is_error": None, "result_present": False, "rpc_error_code": -32601}
        require(new == expected, "tasks_matrix_parity")


def verify_tasks_evidence(
    manifest_path: Path, root: Path, manifest: dict, upstream: dict, *,
    project: bool = False, expiry_digest: str | None = None,
) -> dict:
    # Original hosted R4 verification has no expiry receipt. The follow-up
    # caller supplies its ledger digest even when the receipt is missing.
    expiry = verify_tasks_final_expiry(root, manifest, expiry_digest) if expiry_digest is not None else None
    reports = {
        name: verify_tasks_collection(root, manifest_path, manifest, name)
        for name in TASKS_SELECTORS
    }
    rows = verify_tools_matrix(root, manifest, manifest)
    frozen = upstream["case_index"]
    verify_cumulative_tools_rows(frozen, rows)
    pmcp = verify_tasks_pmcp(root, manifest_path, manifest)
    observations = {}
    for name in TASKS_OBSERVATIONS:
        path = root / f"{name}.json"
        if not project:
            require(path.is_file(), "tasks_observation_projection_missing")
        expected = tasks_observation_receipt(
            manifest_path, reports[name], root / f"{name}-pytest.json"
        )
        if project:
            publish(path, expected)
        require(projection_digest(load(path)) == projection_digest(expected),
                "tasks_observation_projection")
        observations[name] = digest(path)
    index_path = root / "task-case-index.json"
    index = {
        "schema": "mcp_protocol_tasks_case_index.v3",
        "binding": binding(manifest),
        "manifest_sha256": digest(manifest_path),
        "cases": tasks_case_index(manifest, reports, pmcp, root, frozen, expiry=expiry),
        "applicability": [
            {**asdict(requirement), "storage_roles": list(requirement.storage_roles)}
            for requirement in tasks_index_requirements(expiry_present=expiry is not None)
        ],
    }
    if project:
        publish(index_path, index)
    require(index_path.is_file(), "tasks_case_index")
    submitted = load(index_path)
    keys(submitted, set(index), "tasks_case_index")
    require(all(submitted[field] == index[field] for field in index if field != "cases"),
            "tasks_case_index")
    verify_tasks_index_semantics(
        submitted["cases"], pmcp, frozen,
        expiry_present=expiry is not None,
    )
    verify_tasks_index_rows(submitted["cases"], index["cases"], root)
    return {
        "schema": "mcp_protocol_tasks_outcomes.v1",
        "binding": binding(manifest),
        "manifest_sha256": digest(manifest_path),
        "upstream": TASKS_UPSTREAM_INPUTS,
        "matrix_sha256": projection_digest(rows),
        "case_index_sha256": digest(index_path),
        "observations_sha256": observations,
        "pmcp_sha256": digest(root / "pmcp-after-tasks.json"),
        "suites": {
            name: {"sha256": digest(root / f"{name}-pytest.json"), "required": len(report["cases"])}
            for name, report in reports.items()
        },
    }


TASKS_CONTROL_REJECTIONS = {
    "missing_safe_variants": "tasks_pytest_collection",
    "missing_client_controls": "tasks_pmcp_client_inventory",
    "capacity_errors": "tasks_pmcp_admission",
    "active_result_absent": "tasks_pmcp_result",
    "failed_wrapper_contradiction": "tasks_pmcp_client_outcome",
    "reused_origin": "pmcp_correlated_backend",
    "extraneous_field": "tasks_pmcp_session",
    "missing_task-races": "tasks_observation_projection_missing",
    "missing_legacy-storage": "tasks_observation_projection_missing",
    "empty_task-races": "tasks_observation_projection",
    "empty_legacy-storage": "tasks_observation_projection",
    "summary_storage_disagrees": "tasks_observation",
    "auth_reversed": "tasks_pmcp_auth_order",
    "wrong_writer_refusal": "tasks_pmcp_refusal_mode",
    "wrong_waiting_writer_final_checkpoint": "tasks_checkpoint_retention",
    "wrong_terminal_cancel_identity": "tasks_pmcp_terminal_cancel_identity",
    "missing_task_case_index": "tasks_case_index",
    "noncanonical_index_outcome": "tasks_index_outcome",
    "wrong_index_criterion": "tasks_index_criterion",
    "wrong_index_kind": "tasks_index_kind",
    "wrong_index_protocol": "tasks_index_protocol",
    "wrong_index_parity": "tasks_index_parity",
    "wrong_index_receipt": "tasks_index_receipt",
    "swapped_index_witness_roles": "tasks_index_witness",
    "omitted_index_outcome": "tasks_index_inventory",
    "omitted_applicable_outcome": "tasks_index_applicable",
    "reversed_index_race": "tasks_index_race",
    "admission_as_retrieval": "tasks_index_admission",
    "attempted_missing_uses_backlog": "tasks_observation",
}


def tasks_controls_receipt(manifest_path: Path, root: Path, rejections: dict) -> dict:
    require(rejections == TASKS_CONTROL_REJECTIONS, "tasks_control_rejections")
    return {
        "schema": "mcp_protocol_tasks_rejecting_controls.v1",
        "manifest_sha256": digest(manifest_path),
        "task_outcomes_sha256": digest(root / "task-outcomes.json"),
        "rejections": rejections,
    }


def verify_tasks_rejecting_controls(manifest_path: Path, root: Path) -> dict:
    """Run the board's falsifiers against the final verifier, restoring each original."""
    manifest, upstream = admit_tasks_run(manifest_path, root)
    original = verify_tasks_evidence(manifest_path, root, manifest, upstream)
    pmcp = root / "pmcp-after-tasks.json"
    pmcp_suite = root / "pmcp-after-tasks-pytest.json"
    race_suite = root / "task-races-pytest.json"
    rejects = {}

    def challenge(label: str, path: Path, change: Callable[[dict], None] | None) -> None:
        modified = load(path)
        if change is not None:
            change(modified)
        paths = [path, pmcp_suite] if path == pmcp else [path]
        with tempfile.TemporaryDirectory(prefix=".tasks-control-", dir=root) as saved:
            moved = []
            try:
                for current in paths:
                    backup = Path(saved) / current.name
                    current.rename(backup)
                    moved.append((current, backup))
                if change is not None:
                    if path == pmcp:
                        modified.pop("projection_sha256")
                        modified["projection_sha256"] = projection_digest(modified)
                    publish(path, modified)
                if path == pmcp:
                    report = load(moved[1][1])
                    report["witness_sha256"][pmcp.name] = digest(pmcp)
                    publish(pmcp_suite, report)
                try:
                    verify_tasks_evidence(manifest_path, root, manifest, upstream)
                except ReceiptError as exc:
                    rejects[label] = str(exc)
                else:
                    raise ReceiptError("tasks_negative_control_accepted")
            finally:
                for current, backup in reversed(moved):
                    current.unlink(missing_ok=True)
                    backup.rename(current)

    def drop_safe_variants(report: dict) -> None:
        nodes = [node for node in report["cases"]
                 if "::test_safe_error_retrieval_preserves_ordinary_wire_data[" in node]
        require(len(nodes) == 7, "tasks_negative_control_input")
        for node in nodes:
            report["collected"].remove(node)
            del report["cases"][node]

    def omit_client(report: dict) -> None:
        for session in report["sessions"].values():
            session["cases"].clear()
            for case in (*_TASKS_GATED_BACKEND, "terminal_cancel", "invalid_cursor",
                         "forbidden_task", "forbidden_search_code", "catalog", "describe"):
                session["correlation"].pop(case, None)

    def failed_capacity(report: dict) -> None:
        session = report["sessions"]["capacity"]
        for index in range(256):
            case = f"fill_{index:03}_start"
            session["correlation"][case]["events"][1].update(
                task_status=None, rpc_code=-32602, task_sha256=None, result_present=False,
            )
            session["cases"][case]["backend"][0]["rpc_code"] = -32602

    def absent_active_result(report: dict) -> None:
        for label in ("open", "gated"):
            session = report["sessions"][label]
            bad = {"rpc_code": -32603, "tool_error": None}
            session["correlation"]["active_result"]["events"][1].update(
                bad, result_present=False, related_task_sha256=None,
            )
            session["cases"]["active_result"]["backend"][0].update(bad)

    def wrong_failed_wrapper(report: dict) -> None:
        case = report["sessions"]["gated"]["cases"]["failed_result"]
        case["ok"] = not case["ok"]

    def reused_origin(report: dict) -> None:
        cases = report["sessions"]["gated"]["correlation"]
        duplicate = cases["readmitted_start"]["events"][0]["request"]
        for event in cases["failed_start"]["events"]:
            event["request"] = duplicate
        for case in ("failed_result", "failed_terminal"):
            for event in cases[case]["events"]:
                if event["event"] == "ingress":
                    event["task_origin"] = duplicate

    def reverse_auth_order(report: dict) -> None:
        cases = report["sessions"]["gated"]["correlation"]
        locked, authorized = cases["locked"], cases["authorized"]
        locked["gateway_request"], authorized["gateway_request"] = (
            authorized["gateway_request"], locked["gateway_request"],
        )
        locked_id, authorized_id = (proof["events"][0]["request"] for proof in (locked, authorized))
        for proof, request in ((locked, authorized_id), (authorized, locked_id)):
            for event in proof["events"]:
                event["request"] = request

    def swap_refusals(report: dict) -> None:
        session = report["sessions"]["capacity"]
        for case, tool in (("capacity", "write_summaries"), ("summary_at_capacity", "reindex")):
            session["correlation"][case]["events"][0].update(tool=tool, task_mode=False)
            session["cases"][case]["backend"][0]["tool"] = tool

    def replace_terminal_cancel(report: dict) -> None:
        cases = report["sessions"]["gated"]["correlation"]
        proof = cases["terminal_cancel"]
        proof["client_task_sha256"] = cases["active_start"]["client_task_sha256"]
        proof["gateway"]["task_status"] = "cancelled"

    def remove_retained_checkpoint(report: dict) -> None:
        observation = report["observations"][_TASK_WRITER_PREFIX + "[waiting-writer]"]
        observation["checkpoints"][-1] = {
            "state_sha256": None, "temporary_sha256": None,
            "last_completed_path": None, "remaining_paths": [],
        }

    index = root / "task-case-index.json"
    challenge("missing_task_case_index", index, None)

    def change_summary_row(report: dict, **fields) -> None:
        row = next(row for row in report["cases"]
                   if row["fixture_variant"] == _TASK_SUMMARY_COUNTER_NODE)
        row.update(fields)

    for label, changes in {
        "noncanonical_index_outcome": {"case_id": "TASKS.write_summaries.task_result.backlog"},
        "wrong_index_criterion": {"criterion": "EC-TASKS-7"},
        "wrong_index_kind": {"evidence_kind": "packaged_stdio"},
        "wrong_index_protocol": {"protocol": "2026-07-28"},
        "wrong_index_parity": {"tools_parity": [{
            "case_id": "tools.write_summaries.sync.success", "fixture": "missing", "protocol": "2025-11-25",
        }]},
        "wrong_index_receipt": {"receipt_sha256": "0" * 64},
    }.items():
        challenge(label, index, lambda report: change_summary_row(report, **changes))

    def swap_roles(report: dict) -> None:
        row = next(row for row in report["cases"]
                   if row["fixture_variant"] == _TASK_SUMMARY_COUNTER_NODE)
        ids = row["witness_ids"]
        ids["writer"], ids["reader"] = ids["reader"], ids["writer"]

    def use_backlog(report: dict) -> None:
        report["observations"][_TASK_SUMMARY_COUNTER_NODE]["retrieved"]["summary_missing_chunks"] = 2

    challenge("swapped_index_witness_roles", index, swap_roles)
    challenge("omitted_index_outcome", index, lambda report: report["cases"].pop())

    def remove_applicable_outcome(report: dict) -> None:
        report["cases"] = [row for row in report["cases"]
                           if row["case_id"] != "TASKS.write_summaries.task_result.success"]

    def reverse_index_race(report: dict) -> None:
        for row in report["cases"]:
            if row["fixture_variant"] == "gated/race_cancel":
                row["case_id"] = "TASKS.tasks/cancel.task.cancel_accepted"
            if row["fixture_variant"] == "gated/race_result":
                row["case_id"] = "TASKS.reindex.task_result.cancelled"

    def substitute_retrieval(report: dict) -> None:
        row = next(row for row in report["cases"]
                   if row["fixture_variant"] == "capacity/summary_at_capacity")
        row["case_id"] = "TASKS.write_summaries.task_result.backend_unavailable"

    challenge("omitted_applicable_outcome", index, remove_applicable_outcome)
    challenge("reversed_index_race", index, reverse_index_race)
    challenge("admission_as_retrieval", index, substitute_retrieval)
    challenge("attempted_missing_uses_backlog", root / "legacy-storage-pytest.json", use_backlog)
    challenge("auth_reversed", pmcp, reverse_auth_order)
    challenge("wrong_writer_refusal", pmcp, swap_refusals)
    challenge("wrong_terminal_cancel_identity", pmcp, replace_terminal_cancel)
    challenge("wrong_waiting_writer_final_checkpoint", root / "legacy-storage-pytest.json",
              remove_retained_checkpoint)
    challenge("missing_safe_variants", race_suite, drop_safe_variants)
    challenge("missing_client_controls", pmcp, omit_client)
    challenge("capacity_errors", pmcp, failed_capacity)
    challenge("active_result_absent", pmcp, absent_active_result)
    challenge("failed_wrapper_contradiction", pmcp, wrong_failed_wrapper)
    challenge("reused_origin", pmcp, reused_origin)
    challenge("extraneous_field", pmcp,
              lambda report: report["sessions"]["gated"].update(free_text="unexpected fixture field"))
    for name in TASKS_OBSERVATIONS:
        path = root / f"{name}.json"
        challenge(f"missing_{name}", path, None)
        challenge(f"empty_{name}", path, lambda report: report["observations"].clear())
    def wrong_summary_rows(report: dict) -> None:
        observation = report["observations"][f"{_TASK_SUMMARY_PREFIX}[commit-during-drain]"]
        observation["after_rows"]["target-1"] = "competitor:target-1"

    challenge("summary_storage_disagrees", root / "legacy-storage-pytest.json", wrong_summary_rows)
    require(verify_tasks_evidence(manifest_path, root, manifest, upstream) == original,
            "tasks_positive_not_restored")
    return tasks_controls_receipt(manifest_path, root, rejects)


CLAIMS_BASE = "e1ed0bc5b48a6ad66b065175739af88b9dc89b25"
CLAIMS_EVALUATION = "docs/status/MCP_COMPATIBILITY_EVALUATION.md"
CLAIMS_DOCS = (
    CLAIMS_EVALUATION,
    "docs/SUPPORT_MATRIX.md",
    "docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md",
    "docs/evaluations/mcpeval-prompt-pack.md",
    "docs/validation/mcp-transport-decision.md",
    "docs/validation/mcp-auth-boundary.md",
    "docs/validation/ga-readiness-checklist.md",
)
CLAIMS_SELECTORS = {
    "claims-docs": (
        "tests/docs/test_mcpbase_baseline_audit.py",
        "tests/docs/test_mcpeval_surface_matrix.py",
        "tests/docs/test_mcpeval_evidence_contract.py",
        "tests/docs/test_mcpeval_prompt_pack.py",
        "tests/docs/test_mcpauth_surface_alignment.py",
        "tests/docs/test_mcptasks_protocol_contract.py",
        "tests/docs/test_mcp_measure_note.py::test_measure_note_rejects_edited_claims",
    ),
    "claims-docs-measure-original": (
        "tests/docs/test_mcp_measure_note.py::test_measure_note_requires_ready_scoped_baseline",
    ),
}
CLAIMS_TOOLS_NODES = frozenset(
    node for node in TOOLS_REQUIRED_NODES
    if node.split("::", 1)[0] != "tests/smoke/test_mcp_pmcp_consumer.py"
)
CLAIMS_MATRIX_WITNESSES = frozenset(
    TOOLS_NODE_WITNESSES[node] for node in CLAIMS_TOOLS_NODES if node in TOOLS_NODE_WITNESSES
)


CLAIMS_FINAL_SELECTORS = {
    "claims-wire": (*invocation_selectors("development"), "tests/test_mcpauth_stdio_contract.py"),
    "claims-tools": tuple(
        path for path in TOOLS_SELECTORS if path != "tests/smoke/test_mcp_pmcp_consumer.py"
    ),
    "claims-task-races": TASKS_SELECTORS["task-races"],
    "claims-legacy-storage": TASKS_SELECTORS["legacy-storage"],
    "claims-measure-storage": MEASURE_SELECTORS["measure-storage"],
    "claims-measure-controls": MEASURE_SELECTORS["measure-controls"],
    "claims-controls": ("tests/test_mcp_protocol_receipts.py",),
}


CLAIMS_PROGRESS = ("tests/test_mcp_sync_progress.py",)


def claims_selectors(mode: str, manifest: dict | None = None) -> dict[str, tuple[str, ...]]:
    groups = {**CLAIMS_SELECTORS, **(CLAIMS_FINAL_SELECTORS if mode == "final" else {})}
    if mode == "final" and manifest and manifest.get("successor", {}).get("progress") is not None:
        groups["claims-progress"] = CLAIMS_PROGRESS
    return groups


def claims_observation_contract(group: str, manifest: dict | None = None) -> tuple[str, dict, Callable]:
    if group == "claims-progress":
        if __package__:
            from .claims_progress import verify_race
        else:
            from claims_progress import verify_race
        return "progress_observation", dict.fromkeys(manifest["nodes"][group]), verify_race
    if group == "claims-wire":
        cases = {node: case for kind in ("development_wire", "synthetic_peer")
                 for case, node in TESTS[kind].items()}
        return "wire_observation", cases, lambda node, value: verify_test_observation(cases[node], value)
    if group == "claims-measure-storage":
        return "measure_observation", MEASURE_CASES, verify_measure_case
    return "tasks_observation", TASKS_OBSERVATIONS.get(group.removeprefix("claims-"), {}), verify_tasks_observation


CLAIMS_REQUIRED_DOC_NODES = {
    "tests/docs/test_mcptasks_protocol_contract.py::test_claims_cancel_guidance_matches_sealed_pmcp_outcomes",
    "tests/docs/test_mcpauth_surface_alignment.py::test_mcpauth_docs_freeze_current_auth_boundary",
    "tests/docs/test_mcpauth_surface_alignment.py::test_transport_decision_still_defers_remote_mcp_auth",
    *(f"{CLAIMS_SELECTORS['claims-docs'][-1]}[{variant}]" for variant in (
        "adopt", "decline", "missing_owner", "swapped_markers", "extra_claim",
    )),
}
CLAIMS_ORIGINALS = {
    "wire": {
        "integrated-final/run.json": "e4b0603a71e9dff602f51fd80e14f901a0434ade30162d98110171d4582a80d7",
        "integrated-final/pytest-controls.json": "c55665e4e41c44f366c7eaed808ca60e19436eb65543b7d1626b709fffdded93",
        "integrated-final/pytest-development.json": "f7098e0a943d6bf8e80cccdc20575f6e567c2d934d5a02ddac3861e866172118",
        "integrated-final/pytest-documentation.json": "071a19ccb8ef4d6864696a820c421f12eebc2e80fb5ecc368eb7004688312210",
        "integrated-final-runner/verification.log": "1392d87ba7e90a1039702cc6b39c5b1cf89fc13a75e3734efed179cca7e7039f",
        "integrated-final/wire.json": "88f86014ee78a7df5439f7780a2a4482429d1fbce0f793b5cc84856b64540fa2",
        "integrated-final-runner/verification.json": "db5f70fa80448402cb445fcb0959c56f71878a7a387df38a8ee3aaf7cb42d3f1",
    },
    "tools": {
        "export/tool-outcomes.json": "23126e5ebdf06535ec4369a80694f178a873b865b081306f7672234afc7416bf",
        "original.zip": "b962249af596b0a7f772be4cea228835c4dd732b12d2ee137a3c45fe7e085476",
    },
    "measure": {
        "evidence/run.json": "f9e52d1b21c2c062ee343e9d5283813b5663cda0a87401e66d2e785930dec650",
        "evidence/july-storage.json": "93810cc994de3c01de00d45f66abc086c344d432c5bf40c7ad41bcae98390f12",
        "evidence/client-progress.json": "007b9be1ec766f1a2cf19aaf6289ca563d2ffa5d5f2bf4c5999996faa50038d5",
        "evidence/storage.started": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "evidence/driver.started": "130ec58926cbacca97f92ba29b6ace3158fc26216dc7717fd00e547a8bf28fa4",
        "evidence/client-collection-mode.json": "4ed64209061662a8c1614a5a04d40cf0e0eae84367292ec13effc6eb590a21d3",
        "evidence/pytest-measure-storage.json": "0a9bef2a5c1606d2f8f5b1db236e48c2241a990cd9a7945161de0de73958dede",
        "evidence/pytest-measure-controls.json": "27559f4fadf4f9df17f5a70cce47b91d7607d11d4244c05d72e7a5560bc90bea",
        "evidence/pytest-measure-docs.json": "220d87b1cdd54631df69b4769dd276364d5f998fcde259fff868648192563f9d",
        "verification/verification.log": "f12641ca064f157ef923dd37d6fe0f14179fa787746df3908fb1fd6cab72543a",
        "verification/verification.json": "0a2e42880fd36f0a109286ebbbcbbdf8aab24b6edb05f34af58e2ec6266cc548",
    },
}
CLAIMS_LOCATORS = {
    "wire": ("wire-4588a63-qualify.dq6C25j0", "WIRE implementation lead"),
    "tools": ("run 47046076257 / job 144046053349 / artifact 15692060659", "TOOLS implementation lead"),
    "measure": ("measure-173-qualification.GntqPuc4", "MEASURE implementation lead"),
}
CLAIMS_TASKS = "docs/status/evidence/tasks-r4-followup"
# Reviewed-head/tree equality was independently attested in the #179 interim
# ruling (R1) and checked against both Git objects during the repair. The review
# commits are provenance identifiers. Ordinary clones need only the landings.
CLAIMS_LANDINGS = {
    "runtime": ("cb3436b130a93ffa17b5bc546627367582930f21", "53904d12a1e6e7852c93a02392c1c479aa1f3f29",
                "379a0e548609860f4f6050334f66dec983485dc9", "#175"),
    "reseal": ("04ef6d6016feab08b1348a7d9920ab0387244e49", "83ac4854231cf8dcf28791096b9a07c4c987c48f",
               "51ead9d6d7f93275f9670d969fc3dd8ed13ed897", "#176"),
    "owner": ("322d3c63469e1c949523bd9928233efb742282f7", "77443fd8bc72cabb22591b7364623b7ba52c5129",
              "fe7053d639833c002f1653b40d69f7c8ab07217f", "#177"),
    "tools": ("cedd0325c839784b10edde05399e11a408ddf787", "9e19389420522720bf0a1a9c342637da6773e601",
              "76f720080c234efd02aa7f725f741195a6bf90cd", "#172"),
}


def claims_git(*args: str) -> bytes:
    try:
        return subprocess.check_output(
            ["git", "--no-replace-objects", *args], cwd=Path(__file__).resolve().parents[1],
            stderr=subprocess.DEVNULL, timeout=15,
        )
    except subprocess.CalledProcessError as exc:
        if args[:2] == ("merge-base", "--is-ancestor") and exc.returncode == 1:
            if claims_git("rev-parse", "--is-shallow-repository").strip() == b"false":
                raise ReceiptError("claims_landing_not_ancestor") from exc
        raise ReceiptError("claims_history_unavailable") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReceiptError("claims_history_unavailable") from exc


def claims_landing(kind: str) -> dict[str, str]:
    landed, reviewed, tree, pr = CLAIMS_LANDINGS[kind]
    require(claims_git("show", "-s", "--format=%s", landed).rstrip().endswith(
        f"({pr})".encode()
    ), "claims_landing")
    claims_git("merge-base", "--is-ancestor", landed, CLAIMS_BASE)
    require(claims_git("rev-parse", f"{landed}^{{tree}}").strip() == tree.encode(),
            "claims_landing_tree")
    return {"landed_revision": landed, "reviewed_revision": reviewed, "tree": tree, "pr": pr}


def claims_tasks(checkout: Path) -> dict:
    landings = {kind: claims_landing(kind) for kind in ("runtime", "reseal", "owner")}
    owner = CLAIMS_LANDINGS["owner"][0]
    for path in ("README.md", "reseal-entry.json"):
        require((checkout / CLAIMS_TASKS / path).read_bytes()
                == claims_git("show", f"{owner}:{CLAIMS_TASKS}/{path}"), "claims_tasks_owner")
    reseal_path = checkout / CLAIMS_TASKS / "reseal-entry.json"
    seal_hash = digest(reseal_path)
    require(seal_hash == "7775dadf928c48a8ddf0ad261fd0270064e7933b419f68d1d0c2068138585542",
            "claims_tasks_reseal")
    sealed = json.loads(reseal_path.read_bytes())
    entry = sealed["entry"]
    require(sealed["timestamp"] == "2026-12-03T13:43:18Z"
            and entry["tools_rows"] == 373 and entry["unchanged_tools_rows"] == 368
            and len(entry["changed_tools_rows"]) == 5, "claims_tasks_reseal")
    for path, expected in entry["receipt_sha256"].items():
        original = claims_git("show", f"{CLAIMS_LANDINGS['reseal'][0]}:{CLAIMS_TASKS}/{path}")
        current = (checkout / CLAIMS_TASKS / path).read_bytes()
        require(current == original and hashlib.sha256(current).hexdigest() == expected,
                "claims_tasks_sealed_receipt")
    index = json.loads((checkout / CLAIMS_TASKS / "task-case-index.json").read_bytes())
    require(len(index["cases"]) == 121 and len(index["applicability"]) == 79,
            "claims_tasks_index")
    return {
        "owner_revision": owner, "landings": landings, "recorded_at": "2026-12-03T15:50:45Z",
        "disposition": "tasks_exit_seven_reviewed_scopes",
        "witness_rows": 121, "applicability_requirements": 79,
        "evidence_only": ["admission", "registry", "pmcp_local"],
        "seal_sha256": seal_hash, "receipts": entry["receipt_sha256"],
        "presidential_decision_attributed_sha256": (
            "1e54fa6b6c39d9ee8952f1ff0dd9c4c67e642fd0a23735816a1ac02723f21cd4"
        ),
    }


def claims_gap(kind: str, missing: list[str]) -> dict:
    locator, owner = CLAIMS_LOCATORS[kind]
    return {
        "input": kind, "locator": locator, "owner": owner, "reason": "originals_unavailable",
        "missing": missing, "next_condition": "supply_original_manifest_receipts_and_custody_for_validation",
    }


def claims_original(kind: str, locator: str | None) -> tuple[Path | None, dict | None]:
    if locator is None:
        return None, claims_gap(kind, list(CLAIMS_ORIGINALS[kind]))
    base = Path(locator)
    private(base, directory=True)
    missing = []
    for name, expected in CLAIMS_ORIGINALS[kind].items():
        path = base / name
        if not path.exists() and not path.is_symlink():
            missing.append(name)
            continue
        require(digest(private(path)) == expected, "claims_original_digest")
    if missing:
        return None, claims_gap(kind, missing)
    return base, None


def claims_runner(base: Path, phase: str, directory: str, exit_code: int,
                  *, arguments: tuple[str, ...] = ()) -> None:
    runner = base / directory
    record = load(runner / "verification.json")
    require(record["suite"]["argv"] == ["bash", "scripts/check_mcp_protocol_phase.sh", phase, *arguments]
            and type(record["suite"]["exit_code"]) is int
            and record["suite"]["exit_code"] == exit_code
            and record["log_sha256"] == digest(private(runner / "verification.log")),
            "claims_historical_runner")


def claims_measured_scope(client: dict, manifest: dict) -> dict | None:
    """Project the exact measured pair after the native receipt verifier accepts it."""
    disposition = client["disposition"]
    if disposition == "open":
        return None
    require(disposition in {"adopt", "decline"}
            and client["schema"] == "mcp_protocol_client_progress.v2"
            and client["evidence_kind"] == "named_client_instrumented_backend"
            and client["binding"] == binding(manifest), "claims_native_disposition_kind")
    fields = ("client", "reference", "operation")
    require(all(client[key] == manifest["measure"][key] for key in fields),
            "claims_native_disposition_scope")
    baseline = client["runs"]["baseline"]
    native = baseline["native"]
    require(baseline["july_status"] is True and native["version"] == client["version"],
            "claims_native_disposition_scope")
    return {
        **{key: client[key] for key in (*fields, "version", "disposition", "reason")},
        "protocol": JULY, "fixture_sha256": baseline["fixture"],
        "config_sha256": manifest["config_sha256"],
        "default_timeout_ms": native["default_timeout_ms"],
        "effective_timeout_ms": native["effective_timeout_ms"],
        "deadline_mode": native["deadline_mode"],
    }


def claims_measure(base: Path, original_note: str | None) -> dict:
    if __package__:
        from .validate_mcp_measure_note import render, validate
    else:
        from validate_mcp_measure_note import render, validate

    evidence = base / "evidence"
    admitted = load(evidence / "run.json")
    original = read_measure_storage(evidence, admitted)
    replay = read_measure_storage(evidence, admitted, replay=True)
    verify_measure_controls(evidence, admitted)
    require(all(
        measure_stable_projection(node, row) == measure_stable_projection(node, replay["cases"][node])
        for node, row in original["cases"].items()
    ), "measure_replay_projection")
    client = read_client_original(evidence, admitted)
    note = claims_git("show", f"2d95a9fb0abac8dc9433d42df303416e37901ae1:{CLAIMS_EVALUATION}")
    start = load(evidence / "driver.started")
    # The landed Git blob preserves the original note bytes. Git does not
    # retain the collector's filesystem mtime for that note.
    observed = measure_inputs(evidence, evidence / "unused-note")
    observed["note"] = hashlib.sha256(note).hexdigest()
    require(start["binding"] == binding(admitted) and start["inputs"] == observed,
            "measure_start_inputs")
    require(original["captured_ns"] < client["collected_ns"] <= start["started_ns"]
            <= replay["captured_ns"] and all(
                (evidence / path).stat().st_mtime_ns <= start["started_ns"]
                for path in ("july-storage.json", "client-progress.json")
            ), "measure_original_chronology")
    validate(note.decode(), render(evidence, admitted))
    if original_note is not None:
        note_path = Path(original_note)
        require(note_path.resolve() == note_path and note_path.is_absolute()
                and note_path.is_file() and note_path.read_bytes() == note, "claims_measure_note_bytes")
        verify_measure_custody(evidence, admitted, note_path, original, client, replay)
    claims_runner(base, "MEASURE", "verification", 1)
    return {
        "disposition": client["disposition"], "binding": binding(admitted),
        "measured_scope": claims_measured_scope(client, admitted),
        "receipts": CLAIMS_ORIGINALS["measure"], "note_sha256": observed["note"],
        "note_custody": ("original_bytes_and_chronology_checked" if original_note
                         else "landed_original_bytes_filesystem_timestamp_unverified"),
    }


def claims_tools(base: Path, before_path: str | None) -> tuple[dict, list[str]]:
    landing = claims_landing("tools")
    qualified = landing["reviewed_revision"]
    export = base / "export"
    outcomes = load(export / "tool-outcomes.json")
    require(outcomes["source_revision"] == qualified and outcomes["scope"] == "full_suite"
            and len(outcomes["case_index"]) == 373 and projection_digest(outcomes["case_index"])
            == "c45e3a0d7ba2c9d6c763b195a983a643458c3f988e8360e4577d1be3a426e9ee",
            "claims_tools_case_index")
    files = {
        **outcomes["witness_sha256"],
        "tools-pytest.json": outcomes["pytest_sha256"],
        "pmcp-after-tools.json": outcomes["pmcp_after_sha256"],
        "pmcp-supplement-before.json": outcomes["pmcp_retrospective_baseline_sha256"],
        "pmcp-supplement-after-tools.json": outcomes["pmcp_supplement_candidate_sha256"],
        "pmcp-supplement-comparison.json": outcomes["pmcp_supplement_comparison_sha256"],
        "index_it_mcp-1.6.0-py3-none-any.whl": outcomes["wheel_sha256"],
    }
    before_name = "original pmcp-before.json"
    require(outcomes["pmcp_before_sha256"] == TOOLS_ORIGINAL_BEFORE_SHA256,
            "claims_tools_before_digest")
    witnesses = {name: (export / name, sha256) for name, sha256 in files.items()}
    witnesses[before_name] = (Path(before_path) if before_path else None,
                              TOOLS_ORIGINAL_BEFORE_SHA256)
    missing, checked = [], set()
    for name, (path, expected) in witnesses.items():
        require(Path(name).name == name, "claims_tools_witness_path")
        if path is None or (not path.exists() and not path.is_symlink()):
            missing.append(name)
        else:
            require(digest(private(path)) == expected, "claims_tools_witness_digest")
            checked.add(name)
    # Only original, digest-bound exports use v1. A replay always enters
    # verify_tools_matrix and must supply v2, even for these same case IDs.
    for era in (PMCP_PROTOCOL, JULY):
        installed = f"tools-installed-{era}.json"
        if installed not in checked:
            continue
        catalog = load(export / installed)["sessions"]["ready"]["catalog"]
        for tool, variant in TOOLS_INJECTED_CASES.values():
            filename = f"tools-injected-{era}-{tool}-{variant}.json"
            if filename in checked:
                verify_historical_tools_injected_effect(
                    load(export / filename), tool, variant, era, catalog[tool],
                )
    checkpoints = {}
    for name, checkpoint in ((before_name, "before"), ("pmcp-after-tools.json", "after-tools")):
        path, expected = witnesses[name]
        status = {
            "expected_sha256": expected,
            "bytes_verified": name in checked,
            "projection_verified": False,
        }
        checkpoints[checkpoint] = status
        if name not in checked:
            continue
        receipt = load(path)
        identity = ("source_revision", "lock_sha256", "wheel_sha256", "config_sha256",
                    "gateway_wheel_sha256", "gateway_entrypoint_sha256")
        ingress = receipt["schema"] == "mcp_protocol_pmcp.v2"
        if ingress:
            identity += ("gateway_dependencies_sha256",)
        # The original byte digest above independently binds these identities.
        projection = verify_pmcp_checkpoint(
            path, {key: receipt[key] for key in identity}, checkpoint, require_ingress=ingress,
        )
        status["projection_verified"] = True
        status["projection_sha256"] = projection["projection_sha256"]
    ordinary_checked = all(
        status["bytes_verified"] and status["projection_verified"]
        for status in checkpoints.values()
    )
    return {
        "source_revision": qualified, "landed_revision": landing["landed_revision"],
        "landing": landing,
        "wheel_sha256": outcomes["wheel_sha256"],
        "case_index_sha256": projection_digest(outcomes["case_index"]),
        "receipts": CLAIMS_ORIGINALS["tools"], "witness_count": len(checked),
        "ordinary_pmcp": checkpoints,
        "ordinary_pmcp_intake": ("retained_evidence_checked" if ordinary_checked and not missing
                                 else "retained_evidence_partial"),
        "verification_scope": ("partial_retained_witness_checks" if missing
                               else "retained_byte_digests_and_ordinary_pmcp_projections"),
    }, missing


def claims_earlier_installed_tools(export: Path, outcomes: dict) -> dict:
    """Keep installed earlier-revision outcomes separate from WIRE handshake fixtures."""
    wheel = Path(export / "index_it_mcp-1.6.0-py3-none-any.whl")
    version = wheel_version(wheel)
    result = {}
    for protocol in ("2024-11-05", "2025-03-26"):
        path = export / f"tools-installed-{protocol}.json"
        digest_verified = outcomes["witness_sha256"][path.name]
        require(digest(private(path)) == digest_verified, "claims_tools_witness_digest")
        observed = load(path)
        require(
            observed["source_revision"] == outcomes["source_revision"]
            and observed["wheel_sha256"] == outcomes["wheel_sha256"]
            and observed["protocol"] == protocol,
            "claims_earlier_runtime_binding",
        )
        ready = observed["sessions"]["ready"]
        launcher = ready["entrypoint_sha256"]
        require(is_digest(launcher), "claims_earlier_launcher")
        verify_tools_packaged_observation(
            observed, sessions={"cold", "ready"}, version=version, entrypoint_sha256=launcher,
        )
        verify_tools_installed_cases(observed["cases"], ready["catalog"])
        rows = [
            tools_case_projection(case_id, observed, case, ready["catalog"].get(case_id.split(".")[1]))
            for case_id, case in sorted(observed["cases"].items())
        ]
        require(rows == [
            row for row in outcomes["case_index"]
            if row["protocol"] == protocol and row["fixture"] == "installed_lexical"
        ], "claims_earlier_case_projection")
        result[protocol] = {
            "receipt": path.name, "receipt_sha256": digest_verified, "wheel_version": version,
            "source_revision": observed["source_revision"], "wheel_sha256": observed["wheel_sha256"],
            "runtime": ready["identity"]["versions"], "cases": rows,
        }
    return result


def claims_tools_archive(base: Path, original: dict, ordinary: dict) -> dict:
    """Check the archived full verifier run and retrospective checkpoint chronology."""
    export = base / "export"
    runner_path = export / "verification.json"
    require(digest(private(runner_path)) ==
            "535d355614ca774bb04da894db5453c9ad73d3304a6de0232e28dded60166742",
            "claims_tools_runner_digest")
    claims_runner(base, "TOOLS", "export", 0)
    runner = load(runner_path)
    wire_path = export / "wire.json"
    require(digest(private(wire_path)) ==
            "1118b3c8332729fa77edd9a43242ae11e8d2b835b56577d82213fe4b72614726",
            "claims_tools_archive_wire")
    wire = load(wire_path)
    require(wire["binding"]["phase"] == PHASE and all(
        wire["binding"][key] == ordinary[key] for key in ("source_revision", "lock_sha256", "wheel_sha256")
    ), "claims_tools_archive_wire")
    verify_wire(export, {
        **wire["binding"], "wheel": str(export / "index_it_mcp-1.6.0-py3-none-any.whl"),
    })
    before_path = export / "pmcp-supplement-before.json"
    after_path = export / "pmcp-supplement-after-tools.json"
    before, after = load(before_path), load(after_path)
    for key in ("source_revision", "lock_sha256", "wheel_sha256", "gateway_wheel_sha256"):
        require(before[key] == original[key], "claims_tools_retrospective_origin")
    require(original["config_sha256"] == ordinary["config_sha256"]
            and original["gateway_wheel_sha256"] == ordinary["gateway_wheel_sha256"]
            and original["nonce"] != ordinary["nonce"], "claims_tools_ordinary_origin")
    expected = {key: ordinary[key] for key in (
        "source_revision", "lock_sha256", "wheel_sha256", "gateway_wheel_sha256",
        "gateway_entrypoint_sha256", "gateway_dependencies_sha256",
    )}
    comparison = verify_pmcp_supplement_pair(
        before_path, after_path, expected, collector_revision=TASKS_QUALIFIED_TOOLS,
    )
    require(load(export / "pmcp-supplement-comparison.json") == comparison,
            "claims_tools_supplement_comparison")
    require(datetime.fromisoformat(before["observed_at"])
            < datetime.fromisoformat(after["observed_at"])
            < datetime.fromisoformat(runner["started_at"])
            < datetime.fromisoformat(runner["finished_at"]), "claims_tools_archive_chronology")
    return {
        "runner_sha256": digest(runner_path), "runner_log_sha256": runner["log_sha256"],
        "wire_sha256": digest(wire_path),
        "started_at": runner["started_at"], "finished_at": runner["finished_at"],
        "retrospective_baseline_observed_at": before["observed_at"],
        "candidate_supplement_observed_at": after["observed_at"],
        "comparison": comparison,
    }


def claims_wire(base: Path) -> dict:
    evidence = base / "integrated-final"
    admitted = load(evidence / "run.json")
    wheel = Path(admitted["wheel"])
    require(digest(private(wheel)) == admitted["wheel_sha256"], "claims_wire_wheel")
    install = private(Path(admitted["install_root"]), directory=True)
    record = load(install / "install.json")
    require(all(record[key] == admitted[key] for key in ("source_revision", "lock_sha256", "wheel_sha256", "wheel"))
            and record["entrypoint"] == str(install / "venv/bin/index-it-mcp")
            and digest(Path(record["entrypoint"])) == record["entrypoint_sha256"],
            "claims_wire_install")
    require(record["dependencies"] == verify_install_files(install, record), "claims_wire_install")
    verify_wire(evidence, admitted)
    verify_pytest(evidence, admitted)
    claims_runner(base, "WIRE", "integrated-final-runner", 0)
    return {"binding": binding(admitted), "receipts": CLAIMS_ORIGINALS["wire"]}


def admit_claims(manifest_path: Path, root: Path, mode: str) -> dict:
    checkout = Path(__file__).resolve().parents[1]
    private(root, directory=True)
    verify_external_root(root, checkout, checkout)
    require(not manifest_path.is_relative_to(root) and not manifest_path.is_relative_to(checkout),
            "claims_independent_manifest")
    private(manifest_path.parent, directory=True)
    manifest = load(manifest_path)
    fields = {"schema", "phase", "mode", "nonce", "owner", "verifier_revision",
              "verifier_python", "lock_sha256", "platform", "originals", "nodes"}
    if mode == "final":
        fields.add("replay")
    require(type(manifest) is dict and manifest.get("mode") == mode, "claims_mode")
    successor = mode == "final" and manifest.get("schema") == "mcp_claims_run.v2"
    if successor:
        fields.add("successor")
    keys(manifest, fields)
    require((successor or manifest["schema"] == "mcp_claims_run.v1") and manifest["phase"] == "CLAIMS",
            "claims_mode")
    require(is_digest(manifest["nonce"], 32) and type(manifest["owner"]) is int
            and manifest["owner"] == os.getuid(), "claims_manifest_identity")
    require(manifest["verifier_revision"] == git_revision(checkout)
            and manifest["verifier_python"] == sys.executable
            and manifest["lock_sha256"] == digest(checkout / "uv.lock")
            and manifest["platform"] == [platform.system(), platform.machine()], "claims_verifier")
    keys(manifest["originals"], set(CLAIMS_ORIGINALS) | {"tools_before", "measure_note"}, "claims_original_inventory")
    for value in manifest["originals"].values():
        require(value is None or (type(value) is str and Path(value).is_absolute()
                and not root.is_relative_to(Path(value)) and not Path(value).is_relative_to(root)),
                "claims_original_location")
    if successor:
        keys(manifest["successor"], {"review_revision", "tools", "measure", "pmcp", "progress"},
             "claims_successor_inventory")
        review = manifest["successor"]["review_revision"]
        require(review is None or is_digest(review, 40), "claims_review_revision")
        locations = [root, *(Path(p) for p in manifest["originals"].values() if p)]
        if manifest["replay"] is not None:
            locations.append(Path(manifest["replay"]["manifest"]).parent)
        for kind in ("tools", "measure", "pmcp", "progress"):
            value = manifest["successor"][kind]
            if value is not None:
                path = Path(value)
                require(path.is_absolute() and path.resolve() == path
                        and not path.is_relative_to(checkout)
                        and all(not path.is_relative_to(p) and not p.is_relative_to(path)
                                for p in locations), "claims_successor_location")
                locations.append(path)
    if mode == "final" and manifest["replay"] is not None:
        replay = manifest["replay"]
        keys(replay, {"manifest", "manifest_sha256"})
        replay_path = Path(replay["manifest"])
        require(
            replay_path.name == "run.json" and replay_path.parent.parent == root.parent
            and replay_path.parent != root
            and digest(private(replay_path)) == replay["manifest_sha256"],
            "claims_replay_manifest",
        )
        candidate = load(replay_path)
        require(
            candidate["phase"] == "CLAIMS" and candidate["nonce"] != manifest["nonce"]
            and all(candidate[key] == manifest[key] for key in (
                "verifier_revision", "lock_sha256", "platform", "owner", "verifier_python",
            )),
            "claims_replay_binding",
        )
    groups = claims_selectors(mode, manifest)
    keys(manifest["nodes"], set(groups), "claims_report_groups")
    for group, selectors in groups.items():
        nodes = manifest["nodes"][group]
        require(type(nodes) is list and nodes and all(type(node) is str and any(
            node == selector or node.startswith((selector + "::", selector + "["))
            for selector in selectors
        ) for node in nodes) and nodes == sorted(set(nodes)), "claims_node_inventory")
    require(CLAIMS_REQUIRED_DOC_NODES <= set(manifest["nodes"]["claims-docs"])
            and manifest["nodes"]["claims-docs-measure-original"]
            == list(CLAIMS_SELECTORS["claims-docs-measure-original"]), "claims_required_nodes")
    if mode == "final":
        for group in CLAIMS_FINAL_SELECTORS:
            _, cases, _ = claims_observation_contract(group)
            required = set(cases)
            if group == "claims-tools":
                required.update(CLAIMS_TOOLS_NODES)
            elif group == "claims-measure-controls":
                required.update(measure_control_nodes("measure-controls"))
            elif group == "claims-controls":
                required.update(f"tests/test_mcp_protocol_receipts.py::{name}" for name in (
                    "test_claims_reconcile_controls", "test_claims_installed_declaration_controls",
                    "test_claims_matrix_wrong_group_and_missing_witness",
                ))
            require(required <= set(manifest["nodes"][group]), "claims_required_nodes")
        for name in TASKS_OBSERVATIONS:
            require(projection_digest(manifest["nodes"][f"claims-{name}"]) == TASKS_COLLECTION_SHA256[name],
                    "claims_tasks_collection")
    verify_pytest_plugins(checkout)
    require(
        digest(checkout / "specs/phase-plans-v14.md")
        == "5ae4b86f30a2ada4c9051fb8717ea51334dc476b3449b3d483b95e5597d8a2d3"
        and digest(checkout / "specs/phase-plans-v14-review/decisions-r3.md")
        == "7572744f2aee0b8fa327dd69ad5dd6b437770e9688f49df343c45c4b3e18631f",
        "claims_signed_roadmap",
    )
    verify_checkout(checkout, manifest["verifier_revision"], "CLAIMS")
    require(not claims_git("diff", "HEAD", "--", "docs"),
            "claims_dirty_verifier: commit or undo the changes under docs/ first")
    return manifest


def claims_matrix_witnesses(root: Path) -> dict[str, str]:
    require(all((root / name).exists() for name in CLAIMS_MATRIX_WITNESSES),
            "claims_matrix_witness_missing")
    return {name: digest(private(root / name)) for name in sorted(CLAIMS_MATRIX_WITNESSES)}


def claims_report_binding(manifest_path: Path, manifest: dict, group: str) -> dict:
    original = manifest["originals"]["measure"] if group == "claims-docs-measure-original" else None
    return {
        "phase": "CLAIMS", "mode": manifest["mode"], "nonce": manifest["nonce"],
        "verifier_revision": manifest["verifier_revision"], "manifest_sha256": digest(manifest_path),
        "group": group, "argv_sha256": projection_digest(
            PYTEST_OPTIONS + claims_selectors(manifest["mode"], manifest)[group]
        ),
        "original_manifest_sha256": CLAIMS_ORIGINALS["measure"]["evidence/run.json"] if original else None,
    }


CLAIMS_DOC_DIGESTS = dict(zip(CLAIMS_DOCS, (
    "3a0a96cc946de67a43956e3a944f08eff7dec79b49a3bee58a7fa0efd2f12710",
    "546cb47c34ce018a6167abc95a1b41eb2197025a6bcd927ed0013c19e6077c86",
    "0a87cf61266355b6e308f830407c3a94027f0e1f9cdc10009da53583946c40d6",
    "2c1cff3b1304dc04e1a4762332fe0998befafe89b33581b4d7bf71da9e1e6002",
    "1fffaac958bc0ebb9e9d7c8584deeac4b5ba8071c86a5305938b7429a9853b4d",
    "aefcd816f4fa9e16160b6be2eb3a7b956f6a749d70949fc41b7162e828c7f7b6",
    "368bb9a30decd2175e9677106d9385c01801162128f7008239d60c9ac0b4a2e2",
), strict=True))


CLAIMS_SUPPORT_MATRIX = "docs/SUPPORT_MATRIX.md"
# Reviewed corrections to matrix text that is otherwise frozen at CLAIMS_BASE. Each
# pair is the text there and the text now. Correct a pair here, or add one, in the
# commit that changes the matrix. tests/test_baml_contract.py wants the BAML version too.
CLAIMS_MATRIX_CORRECTIONS = (
    (
        b'  negotiate 2025-11-25; Claude Code 2.1.x negotiates 2026-07-28. Both serve the\n'
        b'  same tools and results in the earlier client observations. July 2026 models\n',
        b'  negotiate 2025-11-25. The installed July probe used `wire-probe/0`.\n'
        b'  A development fixture sent `claude-code/2.1.321` metadata. Neither\n'
        b'  observation establishes July negotiation by a native Claude Code client\n'
        b'  across the 2.1 series. The July 2026 protocol models\n',
    ),
    (
        b'BAML generation and runtime are pinned together at 0.23.0; regeneration is\n',
        b'BAML generation and runtime are pinned together at 0.28.0; regeneration is\n',
    ),
    # The old text said that `reindex` always needs `ready`. A `reindex` of the whole
    # repository is how the states in _RECOVERABLE_REINDEX_STATES (cli/tool_handlers.py)
    # are repaired. Only a file or folder in it is refused with `full_rebuild_required`.
    # The summary writers check readiness first, so they name `rebuild_in_progress` only
    # while the index is `ready`.
    (
        b'(`reindex`, `write_summaries`, `summarize_sample`) still require `ready`, and\n'
        b'while `rebuild` is set the summary writers (`write_summaries`, including task\n'
        b'mode, and `summarize_sample` with `persist: true`) return `code:\n'
        b'"rebuild_in_progress"` instead of writing into the generation about to be\n'
        b'replaced (retry after it publishes). Every',
        b'(`reindex`, `write_summaries`, `summarize_sample`) still require `ready`, except\n'
        b'that a `reindex` of the whole repository, not of a path in it, also runs in the\n'
        b'states a rebuild repairs, such as `stale_commit`, `missing_provenance` and\n'
        b'`scheme_mismatch`, unless tracked files are edited. In all these cases such a\n'
        b'`reindex` runs only without a task; with one it returns `code:\n'
        b'"task_scope_unsupported"`. The Python client\'s\n'
        b'`reindex` always requires `ready`. While `rebuild` is set and the index is\n'
        b'`ready`, the summary writers (`write_summaries`, including task mode, and\n'
        b'`summarize_sample` with `persist: true`) return `code: "rebuild_in_progress"`\n'
        b'instead of writing into the generation about to be replaced (retry after it\n'
        b'publishes). In any other state they are refused with that state.\n'
        b'Every',
    ),
    # Parser stack and grammar cache: treesitter-chunker 8 (#166).
    (
        b'The parser stack is treesitter-chunker 7.x, tree-sitter 0.26.x and\n'
        b'tree-sitter-language-pack 1.20.x (Consiliency/Code-Index-MCP#115). Support\n',
        b'The parser stack is treesitter-chunker 8.x, tree-sitter 0.26.x and\n'
        b'tree-sitter-language-pack 1.20.0 (Consiliency/Code-Index-MCP#115). Verified\n'
        b'prewarm in chunker 8.0.0 requires that exact language-pack release. Support\n',
    ),
    (
        b'  network access is available; `mcp-index grammars check` verifies every\n'
        b'  grammar loads offline. A cold cache with no network fails with\n',
        b'  network access is available. It first caches the platform parser bundle\n'
        b'  after checking it against the release manifest, size and SHA-256 pinned in\n'
        b'  treesitter-chunker 8, then extracts every registry grammar from that bundle,\n'
        b'  and fails if the bundle cannot be verified. Neither the cache folder nor a\n'
        b'  folder above it may be group- or world-writable (mode 775 or 777); sticky\n'
        b'  folders above it, such as `/tmp`, are fine. `mcp-index grammars check` verifies\n'
        b'  every grammar loads offline. A cold cache with no network fails with\n',
    ),
    (
        b'  7.x indexes are stamped `treesitter_chunk_id_v7`. An index built with 6.x\n'
        b'  (`treesitter_chunk_id_v6`) or 4.x (`treesitter_chunk_id_v4`) reports\n'
        b'  `scheme_mismatch`, fails closed and needs a full `reindex`; it is never mixed\n'
        b'  with 7.x ids. The 7.x chunk-id algorithm is unchanged from 6.x for the text\n',
        b'  8.x indexes are stamped `treesitter_chunk_id_v8`. An index built with 7.x\n'
        b'  (`treesitter_chunk_id_v7`), 6.x (`treesitter_chunk_id_v6`) or 4.x\n'
        b'  (`treesitter_chunk_id_v4`) reports `scheme_mismatch`, fails closed and needs\n'
        b'  a full `reindex`; it is never mixed with 8.x ids. The 8.x chunk-id algorithm\n'
        b'  is unchanged from 6.x and 7.x for the text\n',
    ),
    (
        b'  changed ids. Semantic profiles fingerprint the chunker version, so older\n'
        b'  vectors and summaries read as profile-incompatible until rebuilt.\n',
        b'  changed ids. For that reason it keeps the summaries of unchanged files from a\n'
        b'  6.x or 7.x index if the semantic profile, summary endpoint and model are the\n'
        b'  same. Semantic profiles fingerprint the full chunker version, so\n'
        b'  older vectors read as profile-incompatible until rebuilt.\n',
    ),
    # Text that the code, the releases or the image tags had overtaken.
    (
        b'separate PREP and SHIP gates. Support tiers below are unchanged.\n',
        b'separate PREP and SHIP gates. Support tiers below are unchanged.\n'
        b'\n'
        b'Unless a passage names a release, it describes `main`. Published `1.6.0` has no\n'
        b'staged-build serving, summary decisions or role search. It uses\n'
        b'treesitter-chunker 6.x, baml-bridge 0.23.0 and Python 3.12 or newer. Its own\n'
        b'matrix is in the tag `v1.6.0`.\n',
    ),
    (
        b'  was published on 2026-07-19. Publication is not fleet acceptance; v13 is the\n'
        b'  active hardening effort, with progress in `docs/status/V13_EXECUTION.md`.\n',
        b'  was published on 2026-07-19. Publication is not fleet acceptance. The v13\n'
        b'  hardening record is `docs/status/V13_EXECUTION.md`. Current work is indexed in\n'
        b'  `docs/status/V14_EXECUTION.md`.\n',
    ),
    (
        b'| C# | beta | Specialized plugin when importable |',
        b'| C# | beta | Specialized plugin |',
    ),
    (
        b'| Go | beta | Specialized plugin when importable | Specific parser | Sandbox module exists; current env importability can vary | Core | Medium to high | Optional provider/API key | Plugin import may depend on the local environment |',
        b'| Go | beta | Specialized plugin | Specific parser | Default sandbox module | Core | Medium to high | Optional provider/API key | `go doc` lookups need a local `go` command |',
    ),
    (
        b'| `java` extra recommended for static analysis | Medium to high | Optional provider/API key | Import resolution depends on optional `javalang` |',
        b'| `java` extra required (`uv sync --locked --extra java`, with every other extra in use) | Medium to high | Optional provider/API key | Without the extra (`javalang`) the plugin reports `missing_extra` and does not load, and a build names the files it leaves out |',
    ),
    (
        b'| Sensitive extensions are indexed only inside allowed local roots |',
        b'| Default ignore patterns exclude `.env*`, `*.key`, `*.pem`, `*.p12` and `*.log` files |',
    ),
    (
        b'| Non-ready repos fail closed; the artifact is',
        b'| Non-ready repos fail closed, except that a `reindex` of the whole repository runs in the states a rebuild repairs; the artifact is',
    ),
    (
        b'| Python client (`mcp_server.client`, `IndexItClient`) |',
        b'| STDIO session tool (`handshake`) | beta | Needed before the other tools only when `MCP_CLIENT_SECRET` is set | `stdio_runner._build_tool_list()`, `mcp_server/cli/handshake.py` | Guards the local STDIO session only |\n'
        b'| Python client (`mcp_server.client`, `IndexItClient`) |',
    ),
    (
        b'and returns typed `index_unavailable` results instead of dispatching stale indexes |',
        b'and returns typed `index_unavailable` results, except that searches and lookups serve the published generation, labelled `stale_commit`, while a live rebuild indexes a newer commit |',
    ),
    (
        b'| Docker image `ghcr.io/consiliency/code-index-mcp:v1.4.0` | beta | Published container path; `:v1.4.0` and `:latest` are live on GHCR |',
        b'| Docker image `ghcr.io/consiliency/code-index-mcp@sha256:...` | beta | Published container path; the release asset `image-reference.txt` names the digest. The tags `:v1.4.0` and `:latest` are not updated and point to an older release |',
    ),
    (
        b'while `summaries_missing`, `vectors_missing`, `profile_mismatch`, or `semantic_stale` return',
        b'while `enrichment_unavailable`, `summaries_missing`, `vectors_missing`, `vector_dimension_mismatch`, `profile_mismatch`, or `semantic_stale` return',
    ),
    (
        b'  `javascript` grammars, because its plugin loads all three. Document-plugin\n',
        b'  `javascript` grammars, because its plugin loads all three. `html` and `css`\n'
        b'  each need both the `html` and the `css` grammar. Document-plugin\n',
    ),
    # tsconfig.json no longer decides which files are indexed (#225).
    (
        b'| Type-checker project context is best effort |',
        b'| `.ts` and `.tsx` files, whatever `tsconfig.json` leaves out; its path mappings are not used |',
    ),
    # A failed repair is tried again after a wait (#233).
    (
        b'    explicit whole-repository `reindex` also restores full coverage. Automatic\n'
        b'    repair starts only from a `ready` repository, so a repair that fails is not\n'
        b'    retried on every poll.\n',
        b'    explicit whole-repository `reindex` also restores full coverage. A repair that\n'
        b'    fails is not retried on every poll: the ref poller waits longer each time, up\n'
        b'    to 30 minutes, and then rebuilds the whole index.\n',
    ),
    # Files that a plugin cannot parse no longer fail the build (#208).
    (
        b'    `note`) instead of the bare result list, and a `symbol_lookup` not-found\n'
        b'    response carries `coverage`. The left-out languages have no rows, so they\n'
        b'    never appear in results.\n',
        b'    `note`) instead of the bare result list, and every `symbol_lookup`\n'
        b'    response carries `coverage` and `note`, whether or not the symbol was found.\n'
        b'    The left-out languages have no rows, so they never appear in results.\n',
    ),
    (
        b'  - *Prefetched hosts.* With every grammar loadable there is no marker,\n'
        b'    coverage is `complete`, and behaviour is unchanged. An unsafe libs\n'
        b'    directory whose grammars all load is complete coverage too; `get_status`\n'
        b'    reports it as `libs_dir_unsafe`.\n',
        b'  - *Missing extras.* Java files without the `java` extra are handled like files\n'
        b'    of a missing grammar (Consiliency/Code-Index-MCP#233): a build leaves them\n'
        b'    out, names some of them and counts all. `coverage` then also has\n'
        b'    `missing_extras` (`["javalang"]`). The next sync or poll after the extra is\n'
        b'    installed indexes them, without a new commit.\n'
        b'  - *Prefetched hosts.* With every grammar loadable and the `java` extra\n'
        b'    installed no language is left out. An unsafe libs directory whose grammars all\n'
        b'    load is complete coverage too; `get_status` reports it as `libs_dir_unsafe`.\n',
    ),
    (
        b'- **Grammar names.** The public language code `c_sharp` is unchanged; the pack\n',
        b'- **One file that cannot be parsed does not block the index**\n'
        b'  (Consiliency/Code-Index-MCP#208). Markdown with about 2,000 nested `>`\n'
        b'  characters is one example. Every staged build (sync, the ref poller, `reindex`)\n'
        b'  publishes such a file as plain text: text search finds its current content, but\n'
        b'  it has no chunks or vectors, and no symbols except, in Markdown, its title and\n'
        b'  headings. Nothing of its earlier content is kept.\n'
        b'  - *Notice.* `coverage` is `degraded` and also has `incomplete_file_count` and\n'
        b'    `incomplete_files` (`file`, `language` and `reason`, the name of the error).\n'
        b'    The answers and `get_status` rows carry it as described above, empty answers\n'
        b'    too. `get_status` and `mcp-index repository status` name up to 100 files, an\n'
        b'    answer up to 5; the count is exact. Files outside `MCP_ALLOWED_ROOTS` are\n'
        b'    counted but not named. HTTP `/search`, `/symbol` and `/graph/search` say the\n'
        b'    same in the `X-Index-Coverage` header, also for a missing grammar. A scoped\n'
        b'    `reindex` and `mcp-index repository sync` name such files too.\n'
        b'  - *Limit.* A plugin may fail on at most 5 files, counted over the whole index\n'
        b'    and not per update; with more, the build fails as before, and the readiness\n'
        b'    advice says why. As after any failed build, the previous index then serves only\n'
        b'    while it matches the current commit; if it is degraded, its answers still say\n'
        b"    so. A few odd files, such as a parser's own test data, stay below the limit;\n"
        b'    more suggest a broken plugin. HTML and CSS share one plugin. The first build of\n'
        b'    an index also fails if a plugin fails on all of its files and has more than one.\n'
        b'    Later builds do not ask that, so deleting the last good file does not block the\n'
        b'    index. A new clone of such a repository is a first build again: change or\n'
        b'    exclude the files there.\n'
        b'  - *Listed but not counted.* A file is also listed if only its chunks could not\n'
        b'    be made, or if the C# plugin fell back to simple patterns. Such a file never\n'
        b'    failed a build, whatever the error was, and still does not.\n'
        b'  - *What still fails the build.* If the plugin itself gives up on a file, only an\n'
        b'    error about the content is tolerated: a recursion limit, or an unexpected\n'
        b'    value or structure. Timeouts, a lost worker, memory, disk, storage and import\n'
        b'    errors, any error raised from one of these, and errors of an unknown kind then\n'
        b'    fail the build.\n'
        b'  - *Trying again.* The file is parsed again when it changes, on a full rebuild,\n'
        b'    and once by the next sync or poll after the version of this package, Python,\n'
        b'    `treesitter-chunker`, `tree-sitter`, `tree-sitter-language-pack` or `javalang`\n'
        b'    changes. A source checkout edited without a new version is not noticed; run\n'
        b'    `mcp-index repository sync --force-full`. Once every file parses, coverage is\n'
        b'    `complete` again.\n'
        b'  - *Artifacts.* An index with such a file is degraded, so it is not uploaded.\n'
        b'    Change the file, or exclude it with `.mcp-index-ignore`.\n'
        b'  - *Not noticed.* Some plugins skip a part of a file they do not understand\n'
        b'    without an error; coverage stays `complete` then.\n'
        b'- **Grammar names.** The public language code `c_sharp` is unchanged; the pack\n',
    ),
)
# The same for the prompt pack: the server version and the second protocol revision had
# overtaken two expected answers, a whole-repository rebuild refuses task mode, and the
# phase number said nothing to a reader.
CLAIMS_PROMPT_PACK = "docs/evaluations/mcpeval-prompt-pack.md"
CLAIMS_PROMPT_PACK_CORRECTIONS = (
    (
        b'This prompt pack is the repo-owned read-only evaluation corpus for the v8\n'
        b'`MCPEVAL` closeout. Every',
        b'This prompt pack is the repo-owned read-only evaluation corpus of the `MCPEVAL`\n'
        b'phase. Every',
    ),
    (
        b'- Must name MCP `2025-11-25`.\n',
        b'- Must name MCP `2025-11-25`.\n'
        b'- May note that `2026-07-28` is served through `server/discover`.\n',
    ),
    (
        b'- Must mention version `1.2.0`.\n',
        b'- Must mention the server version that `get_status` returns.\n',
    ),
    (
        b'  read-only and documentation-based.\n',
        b'  read-only and documentation-based.\n'
        b'- May note that a whole-repository rebuild refuses task mode.\n',
    ),
    (
        b'- Must mention Streamable HTTP as deferred or unsupported in the current v8\n'
        b'  posture.\n',
        b'- Must mention Streamable HTTP as deferred or unsupported.\n',
    ),
)
# Two passages follow the code instead: what readiness reports and queries get around a
# staged build, and the summarization runtime. Each digest says "a person or agent
# compared this text with the code, and this is the text they read". It is not evidence
# of a test run, a client or a platform. It covers the text between the two markers, so
# any change to a passage needs a new review. Writer fencing, client scope, tiers and
# all other matrix text stay frozen above.
CLAIMS_MATRIX_REVIEWED_TEXT = (
    (
        "staged builds",
        b"\nDuring a staged rebuild or incremental update ", b" Mutating tools\n(`reindex`, ",
        "9f4ae6e9377ef2472216b5cd69fca8b73aa5a9c262cf11a050b53a6f551e1297",
    ),
    (
        "summarization runtime",
        b"\n## Summarization runtime (BAML)\n", b"\n## V13 Verification Boundary\n",
        "c31d2c0bbf2034fa7f2e2f5b1fb4342ba75fd83f893dfa508c930058b43f2b4d",
    ),
)
CLAIMS_MATRIX_DIGEST_COMMAND = (
    'uv run --extra dev python -c "from scripts import protocol_receipts as r; '
    'r.print_reviewed_text_digests()"'
)


def claims_matrix_split(text: bytes) -> tuple[bytes, dict[str, str]]:
    """Return the matrix without its two reviewed passages, and the digest of each."""
    digests = {}
    for name, start, end, _ in CLAIMS_MATRIX_REVIEWED_TEXT:
        left, right = text.find(start) + len(start), text.find(end)
        require(
            text.count(start) == text.count(end) == 1 and left <= right,
            f'claims_matrix_markers: in {CLAIMS_SUPPORT_MATRIX}, the passage "{name}" must '
            f"start after {start.decode()!r} and end before {end.decode()!r}, line breaks "
            "included, and each must occur once. Restore them",
        )
        digests[name] = hashlib.sha256(text[left:right]).hexdigest()
        text = text[:left] + text[right:]
    return text, digests


def print_reviewed_text_digests() -> None:
    """Print the digest of each passage as it is now, for CLAIMS_MATRIX_REVIEWED_TEXT."""
    checkout = Path(__file__).resolve().parents[1]
    for name, value in claims_matrix_split((checkout / CLAIMS_SUPPORT_MATRIX).read_bytes())[1].items():
        print(f"{value}  {name}")


def claims_matrix_remainder(text: bytes) -> bytes:
    """Require the reviewed passages and return the rest, which is frozen."""
    remainder, digests = claims_matrix_split(text)
    for name, _, _, reviewed in CLAIMS_MATRIX_REVIEWED_TEXT:
        require(
            digests[name] == reviewed,
            f'claims_matrix_reviewed_text: the passage "{name}" of {CLAIMS_SUPPORT_MATRIX} '
            "is not the text that was reviewed. Compare each changed sentence with the code. "
            "Then put the new digest in CLAIMS_MATRIX_REVIEWED_TEXT "
            "(scripts/protocol_receipts.py), in the same commit as the text. This prints it: "
            + CLAIMS_MATRIX_DIGEST_COMMAND,
        )
    return remainder


def claims_docs(checkout: Path) -> tuple[dict, list]:
    docs, rows = {}, []
    start, end = b"<!-- V14 CLAIMS START -->", b"<!-- V14 CLAIMS END -->"
    for path, expected in CLAIMS_DOC_DIGESTS.items():
        text = (checkout / path).read_bytes()
        require(text.count(start) == text.count(end) == 1, "claims_docs_delimiters")
        left, right = text.index(start), text.index(end) + len(end)
        block = text[left:right]
        require(hashlib.sha256(block).hexdigest() == expected, "claims_docs_projection")
        original = claims_git("show", f"{CLAIMS_BASE}:{path}")
        remainder = text[:left] + text[right + 1:]
        if path == CLAIMS_EVALUATION:
            require(remainder.replace(b"\n\n\n## WIRE qualification",
                                      b"\n\n## WIRE qualification", 1) == original,
                    "claims_docs_history")
            columns = ("case", "revision", "client", "runtime", "fixture", "verdict",
                       "evidence_tier", "locator")
            for row in block.decode().splitlines():
                if row.startswith("| ") and not row.startswith(("| Case |", "| ---")):
                    rows.append(dict(zip(columns, row[2:-2].split(" | "), strict=True)))
        else:
            if path == CLAIMS_SUPPORT_MATRIX:
                for prior, scoped in CLAIMS_MATRIX_CORRECTIONS:
                    require(original.count(prior) == 1, "claims_docs_history")
                    original = original.replace(prior, scoped, 1)
                # The text at CLAIMS_BASE is only cut; the digests describe today's passages.
                original, _ = claims_matrix_split(original)
                remainder = claims_matrix_remainder(remainder)
                require(
                    remainder == original + b"\n",
                    f"claims_docs_history: {path} changed outside its two reviewed passages, "
                    "where the text is frozen. If the change is right, add the old and new "
                    "text to CLAIMS_MATRIX_CORRECTIONS (scripts/protocol_receipts.py) in the "
                    "same commit",
                )
            if path == CLAIMS_PROMPT_PACK:
                for prior, current in CLAIMS_PROMPT_PACK_CORRECTIONS:
                    require(original.count(prior) == 1, "claims_docs_history")
                    original = original.replace(prior, current, 1)
            require(remainder == original + b"\n", "claims_docs_history")
        docs[path] = hashlib.sha256(text).hexdigest()
    return docs, rows


def claims_wire_row_reference(case: str, source: dict) -> dict:
    """Resolve a dated WIRE claim to the admitted historical probe or reporter."""
    if case in {"wire-july", "wire-november"}:
        filename = "wire.json"
        ids = ([case_id for case_id in PACKAGED if case_id.startswith("july_")]
               if case == "wire-july" else ["november_fresh"])
    else:
        filename = "pytest-development.json"
        if case == "wire-fallback":
            ids = list(TESTS["synthetic_peer"])
        elif case == "sdk-november":
            ids = ["development_child_identity"]
        elif case == "wire-july-dev":
            ids = ["discover_missing_caps", "discover_missing_version", "modern_call_missing_metadata"]
        else:
            ids = [case.replace("wire-model-", "legacy_", 1)]
        require(set(ids) <= TESTS["development_wire"].keys() | TESTS["synthetic_peer"].keys(),
                "claims_wire_row_cases")
    return {
        "receipt": filename,
        "receipt_sha256": source["receipts"][f"integrated-final/{filename}"],
        "cases": ids, "binding": source["binding"],
    }


def claims_tasks_row_references(checkout: Path) -> dict:
    """Bind TASKS claims to the sealed case IDs and their original receipt references."""
    index_path = checkout / CLAIMS_TASKS / "task-case-index.json"
    index = json.loads(index_path.read_bytes())
    cases = index["cases"]
    checkpoint = "pmcp-after-tasks.json"
    tests = {"task-races.json", "task-races-pytest.json", "legacy-storage.json",
             "legacy-storage-pytest.json"}
    scopes = {
        "tasks-pmcp": [row for row in cases if row["receipt"] == checkpoint
                       and row["evidence_kind"] == "pmcp_consumer" and row["protocol"] == PMCP_PROTOCOL
                       and {"gateway", "backend_0"} <= row["witness_ids"].keys()],
        "tasks-pmcp-local": [row for row in cases if row["receipt"] == checkpoint
                             and row["evidence_kind"] == "pmcp_consumer" and row["protocol"] is None
                             and {"gateway", "linked_direct_control"} <= row["witness_ids"].keys()
                             and "backend_0" not in row["witness_ids"]],
        "tasks-wire": [row for row in cases if row["receipt"] in tests
                       and row["protocol"] == PMCP_PROTOCOL and row["evidence_kind"] == "injected_handler"
                       and "wire" in row["witness_ids"]],
        "tasks-storage-registry": [row for row in cases if row["receipt"] in tests
                                   and row["protocol"] is None
                                   and row["evidence_kind"] in {"independent_storage", "injected_handler"}
                                   and {"writer", "schedule"} & row["witness_ids"].keys()],
        "tasks-storage-november": [row for row in cases if row["receipt"] in tests
                                    and row["protocol"] == PMCP_PROTOCOL
                                    and row["evidence_kind"] == "injected_handler"
                                    and {"writer", "observation", "wire_admission"} & row["witness_ids"].keys()],
        "tasks-directory-parity": [cases[31]],
        "tasks-locked-summary-parity": [cases[107]],
        "tasks-packaged-comparator": [row for row in cases if row["receipt"] == checkpoint
                                      and row["protocol"] == PMCP_PROTOCOL
                                      and row["evidence_kind"] == "packaged_stdio"
                                      and row["fixture_variant"] == "gated/paired_file_failure"
                                      and {"admission", "ordinary", "retrieval", "terminal"}
                                      == row["witness_ids"].keys()],
        "tasks-expiry": [row for row in cases if row["receipt"] == "task-expiry-wire.json"
                         and row["protocol"] == PMCP_PROTOCOL and row["evidence_kind"] == "injected_handler"
                         and "wire" in row["witness_ids"]],
    }
    for name, protocol in (("tasks-direct-november", PMCP_PROTOCOL), ("tasks-direct-july", JULY)):
        scopes[name] = [row for row in cases if row["receipt"] == checkpoint and row["protocol"] == protocol
                        and row["evidence_kind"] == "packaged_stdio" and "direct_backend" in row["witness_ids"]]
    for name, operation in (("tasks-directory-parity", "reindex"),
                            ("tasks-locked-summary-parity", "write_summaries")):
        row, = scopes[name]
        require(row["case_id"] == f"TASKS.{operation}.task_result.dispatch_error"
                and row["protocol"] == PMCP_PROTOCOL and row["evidence_kind"] == "injected_handler"
                and "wire" in row["witness_ids"], "claims_tasks_row_scope")
    positions = {id(row): index for index, row in enumerate(cases)}
    references = {}
    for name, rows in scopes.items():
        require(rows, "claims_tasks_row_scope")
        references[name] = {
            "index_sha256": digest(index_path),
            "case_positions": [positions[id(row)] for row in rows],
            "case_ids": sorted({row["case_id"] for row in rows if row["case_id"] is not None}),
            "receipt_sha256": {row["receipt"]: row["receipt_sha256"] for row in rows},
            "witness_sha256": projection_digest([row["witness_ids"] for row in rows]),
        }
    return references


def claims_replay_environment(replay_path: Path, candidate: dict) -> dict:
    return {
        **os.environ, "MCP_PROTOCOL_RUN_MANIFEST": str(replay_path),
        "MCP_PROTOCOL_EVIDENCE_ROOT": str(replay_path.parent),
        "MCP_PROTOCOL_WHEEL": candidate["wheel"],
        "MCP_PROTOCOL_WHEEL_SHA256": candidate["wheel_sha256"],
        "MCP_PROTOCOL_INSTALL_ROOT": candidate["install_root"],
    }


def verify_claims_installed_replay(manifest: dict) -> tuple[Path, dict]:
    require(manifest["replay"] is not None, "claims_installed_replay")
    replay_path = Path(manifest["replay"]["manifest"])
    candidate = load(replay_path)
    # Use the CLI's normal import and environment checks even during read-only reconciliation.
    checked = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "verify-claims-wire",
         "--phase", "CLAIMS", "--mode", "final", "--manifest", str(replay_path),
         "--root", str(replay_path.parent)],
        env=claims_replay_environment(replay_path, candidate),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90,
    )
    require(checked.returncode == 0, "claims_installed_replay")
    return replay_path, candidate


def claims_driver_binding(manifest_path: Path, manifest: dict) -> dict:
    return {"manifest_sha256": digest(manifest_path), "mode": manifest["mode"]}


def claims_replay_binding(manifest_path: Path, manifest: dict) -> dict:
    replay = manifest["replay"]
    return {
        **claims_driver_binding(manifest_path, manifest), "nonce": manifest["nonce"],
        "replay_manifest_sha256": replay["manifest_sha256"] if replay else None,
    }


def run_claims_replay(manifest_path: Path, root: Path, manifest: dict) -> None:
    """Stamp the installed child outcome after it has verified and cleaned up."""
    binding = claims_replay_binding(manifest_path, manifest)
    require(load(root / "driver.started") == claims_driver_binding(manifest_path, manifest),
            "claims_report_marker")
    status_path = root / "replay.status"
    require(not status_path.exists() and not status_path.is_symlink(), "stale_destination")
    replay = manifest["replay"]
    exit_status, receipt_sha256 = None, None
    root_used = False
    if replay is not None:
        replay_path = Path(replay["manifest"])
        candidate = load(replay_path)
        wire = replay_path.parent / "wire.json"
        env = claims_replay_environment(replay_path, candidate)
        checked = subprocess.run(
            ["timeout", "--signal=TERM", "--kill-after=15s", "5m", sys.executable,
             "scripts/release_smoke.py", "--wheel", "--protocol-only", "--protocol-phase", "CLAIMS",
             "--wheel-path", candidate["wheel"], "--wheel-sha256", candidate["wheel_sha256"],
             "--install-root", candidate["install_root"], "--wire-receipt", str(wire)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        exit_status = checked.returncode
        root_used = checked.stderr == b"CLAIMS failed (claims_replay_root_used)\n"
        if exit_status == 0:
            receipt_sha256 = digest(private(wire))
    publish(status_path, {
        "binding": binding, "exit_status": exit_status, "wire_sha256": receipt_sha256,
    })
    if exit_status == 0:
        print("CLAIMS installed stage finished")
    elif root_used:
        print("CLAIMS installed replay failed (claims_replay_root_used)")
    elif exit_status is not None:
        print("CLAIMS installed replay failed")


def finish_claims_group(manifest_path: Path, root: Path, manifest: dict, group: str,
                        pytest_status: int, cleanup_status: int) -> None:
    require(load(root / "driver.started") == claims_driver_binding(manifest_path, manifest),
            "claims_report_marker")
    report = root / f"pytest-{group}.json"
    failure = root / f"failure-{group}.json"
    publish(root / f"completion-{group}.json", {
        "binding": claims_report_binding(manifest_path, manifest, group),
        "pytest_status": pytest_status, "cleanup_status": cleanup_status,
        "report_sha256": digest(private(report)) if report.exists() or report.is_symlink() else None,
        "failure_sha256": digest(private(failure)) if failure.exists() or failure.is_symlink() else None,
    })
    print(f"CLAIMS {group} {'failed' if pytest_status or cleanup_status or failure.exists() else 'passed'}")


def claims_admitted_group(manifest_path: Path, root: Path, manifest: dict, group: str) -> str | None:
    """Return a typed gap, or admit a completed, audited group report."""
    completion = root / f"completion-{group}.json"
    report = root / f"pytest-{group}.json"
    failure = root / f"failure-{group}.json"
    if not completion.exists() and not completion.is_symlink():
        return "required_group_completion_unavailable"
    state = load(completion)
    keys(state, {"binding", "pytest_status", "cleanup_status", "report_sha256", "failure_sha256"})
    expected = claims_report_binding(manifest_path, manifest, group)
    require(state["binding"] == expected and all(
        type(state[key]) is int and state[key] >= 0 for key in ("pytest_status", "cleanup_status")
    ), "claims_group_completion")
    if state["cleanup_status"]:
        return "required_group_cleanup_failed"
    if failure.exists() or failure.is_symlink():
        index = load(failure)
        require(index["schema"] == "mcp_claims_failure_index.v1" and index["binding"] == expected
                and index["exit_status"] == state["pytest_status"]
                and state["failure_sha256"] == digest(failure), "claims_group_failure")
        return "required_group_pytest_failed"
    require(state["failure_sha256"] is None, "claims_group_failure")
    if state["pytest_status"]:
        return "required_group_pytest_failed"
    if not report.exists() and not report.is_symlink():
        return "required_group_report_unavailable"
    require(state["report_sha256"] == digest(private(report)), "claims_pytest_report")
    if group == "claims-controls" and manifest["replay"] is None:
        return "claims_controls_replay_required"
    return None


def claims_admitted_replay(manifest_path: Path, root: Path, manifest: dict) -> tuple[dict | None, str]:
    pending = "integrated_packaged_declaration_replay_pending"
    failed = "integrated_packaged_replay_failed"
    status_path = root / "replay.status"
    if manifest["mode"] != "final":
        return None, pending
    if not status_path.exists() and not status_path.is_symlink():
        return None, failed if manifest["replay"] is not None else pending
    state = load(status_path)
    keys(state, {"binding", "exit_status", "wire_sha256"})
    require(state["binding"] == claims_replay_binding(manifest_path, manifest), "claims_replay_status")
    if manifest["replay"] is None:
        require(state["exit_status"] is None and state["wire_sha256"] is None, "claims_replay_status")
        return None, pending
    require(type(state["exit_status"]) is int, "claims_replay_status")
    if state["exit_status"] != 0:
        require(state["wire_sha256"] is None, "claims_replay_status")
        return None, failed
    path = Path(manifest["replay"]["manifest"]).parent / "wire.json"
    require(is_digest(state["wire_sha256"]) and digest(private(path)) == state["wire_sha256"],
            "claims_replay_status")
    replay_path, candidate = verify_claims_installed_replay(manifest)
    wire = load(path)
    require(digest(path) == state["wire_sha256"] and
            digest(replay_path) == state["binding"]["replay_manifest_sha256"], "claims_replay_status")
    return {
        "binding": wire["binding"], "sha256": state["wire_sha256"],
        "manifest_sha256": digest(replay_path), "versions": wire["probe"]["versions"],
        "python": wire["probe"]["python"],
        "observations": {entry["case_id"]: entry["observation_id"] for entry in wire["declarations"]},
    }, ""


def reconcile_claims(manifest_path: Path, root: Path, mode: str, *, preflight_only: bool = False) -> dict:
    manifest = admit_claims(manifest_path, root, mode)
    checkout = Path(__file__).resolve().parents[1]
    originals, gaps = {}, []
    for kind in CLAIMS_ORIGINALS:
        locator = manifest["originals"][kind]
        original, gap = claims_original(kind, locator)
        if gap:
            gaps.append(gap)
        else:
            originals[kind] = original
    verified = {}
    if "wire" in originals:
        try:
            verified["wire"] = claims_wire(originals["wire"])
        except FileNotFoundError:
            gaps.append(claims_gap("wire", ["retained WIRE wheel or installation"]))
    if "measure" in originals:
        verified["measure"] = claims_measure(originals["measure"], manifest["originals"]["measure_note"])
        if manifest["originals"]["measure_note"] is None:
            gaps.append(claims_gap("measure", ["original dated note timestamp"]))
    if "tools" in originals:
        verified["tools"], missing = claims_tools(originals["tools"], manifest["originals"]["tools_before"])
        if missing:
            gaps.append(claims_gap("tools", missing))
        else:
            base = originals["tools"]
            export = base / "export"
            verified["tools"]["archived_full_verifier"] = claims_tools_archive(
                base, load(Path(manifest["originals"]["tools_before"])),
                load(export / "pmcp-after-tools.json"),
            )
            verified["tools"]["earlier_installed"] = claims_earlier_installed_tools(
                export, load(export / "tool-outcomes.json"),
            )
    successor = manifest["schema"] == "mcp_claims_run.v2"
    if not successor:
        gaps.append({
            "input": "tools", "locator": CLAIMS_LOCATORS["tools"][0],
            "reason": "historical_full_verifier_and_checkpoint_custody_pending",
            "owner": CLAIMS_LOCATORS["tools"][1],
            "next_condition": "validate_original_checkpoint_chronology_and_full_projection_against_approved_manifests",
        })
    tasks = claims_tasks(checkout)
    pmcp_applicability = None
    if mode == "final":
        runtime = tasks["landings"]["runtime"]["landed_revision"]
        paths = ("mcp_server", "baml_sdk", "pyproject.toml", "uv.lock",
                 "tests/smoke/test_mcp_pmcp_consumer.py")
        changed = claims_git("diff", "--name-only", runtime, manifest["verifier_revision"], "--", *paths)
        pmcp_applicability = {
            "baseline_revision": runtime, "candidate_revision": manifest["verifier_revision"],
            "comparison_paths": list(paths), "original_kind_replay_required": bool(changed),
        }
        if changed and not successor:
            gaps.append({
                "input": "pmcp", "locator": "TASKS after-tasks checkpoint",
                "reason": "candidate_pmcp_boundary_changed",
                "owner": "CLAIMS implementation lead",
                "next_condition": "verify_original_kind_after_tasks_on_changed_candidate",
            })
    if successor:
        if __package__:
            from . import claims_successor
        else:
            import claims_successor
        inputs = claims_successor.read_inputs(manifest, verified, pmcp_applicability, gaps)
    else:
        gaps.append({
            "input": "native_measure", "locator": "#173 client-progress.json",
            "reason": "client_version_probe_skipped", "owner": "MEASURE implementation lead",
            "next_condition": "authorized_fixture_july_call_with_native_observers",
        })
    if preflight_only:
        if successor:
            require(not gaps, "claims_successor_inputs_open")
            preflight_collections(root, claims_selectors(mode, manifest), {
                name: projection_digest(nodes) for name, nodes in manifest["nodes"].items()
            })
        return {"measure_docs": "measure" in originals}

    require(load(root / "driver.started") == claims_driver_binding(manifest_path, manifest),
            "claims_report_marker")
    installed, replay_gap = claims_admitted_replay(manifest_path, root, manifest)
    if installed is None:
        gaps.append({
            "input": "july-declaration", "locator": "CLAIMS integrated wire.json",
            "reason": replay_gap,
            "owner": "CLAIMS implementation lead",
            "next_condition": "authorized_integrated_wheel_replay_undeclared_unsupported_declaration_and_obsolete_task_parameter",
        })

    docs, rows = claims_docs(checkout)
    historical_rows = [dict(row) for row in rows] if successor else None
    task_references = claims_tasks_row_references(checkout)
    for row in rows:
        row["date"] = "2026-12-03"
        row["document"] = CLAIMS_EVALUATION + "#interim-compatibility-evaluation-2026-12-03"
        row["upstream"] = row["case"].split("-", 1)[0]
        if row["upstream"] == "sdk":
            row["upstream"] = "wire"
        source = verified.get(row["upstream"])
        row["intake"] = "retained_evidence_checked" if source else "dated_record"
        if source and row["upstream"] == "wire":
            row["verified_reference"] = claims_wire_row_reference(row["case"], source)
        if row["case"] == "tools-pmcp" and source:
            row["intake"] = source["ordinary_pmcp_intake"]
            row["verified_reference"] = source["ordinary_pmcp"]
        if row["upstream"] == "tasks":
            row["intake"] = "landed_owner_and_seal_checked"
            row["verified_reference"] = task_references[row["case"]]
        if row["case"] == "measure-storage" and source:
            row["verified_reference"] = {
                "receipt_sha256": source["receipts"]["evidence/july-storage.json"],
                "cases": sorted(MEASURE_CASES), "binding": source["binding"],
            }
        if row["case"] in {"measure-native", "july-declaration"}:
            row["intake"] = "open"
        if row["case"] == "july-declaration" and installed is not None and not successor:
            row["intake"] = "integrated_packaged_replay_checked"
            row["verified_receipt"] = installed["sha256"]
            row["verified_observations"] = installed["observations"]
            versions = installed["versions"]
            platform_name = " ".join(installed["binding"]["platform"])
            python_version = ".".join(map(str, installed["python"]))
            row.update(
                client="Raw STDIO wire-probe/0",
                runtime=(f"index-it-mcp {versions['index-it-mcp']}, {platform_name}, "
                         f"Python {python_version}, MCP {versions['mcp']}"),
                verdict="Three correlated synchronous complete fixture hits",
                evidence_tier="installed wheel",
                locator="CLAIMS replay/wire.json",
                verified_revision=installed["binding"]["source_revision"],
                wheel_sha256=installed["binding"]["wheel_sha256"],
            )
    reports = {}
    for group in claims_selectors(mode, manifest):
        path = root / f"pytest-{group}.json"
        if group == "claims-docs-measure-original" and "measure" not in originals:
            require(not path.exists() and not path.is_symlink(), "claims_unbound_report")
            continue
        gap = claims_admitted_group(manifest_path, root, manifest, group)
        if gap is not None:
            if mode == "interim":
                require(False, gap)
            gaps.append({
                "input": "final-replay", "locator": group, "reason": gap,
                "owner": "CLAIMS implementation lead",
                "next_condition": "run_and_verify_required_group_on_admitted_candidate",
            })
            continue
        expected = {
            "schema": "mcp_claims_pytest.v1",
            "binding": claims_report_binding(manifest_path, manifest, group),
            "cases": dict.fromkeys(manifest["nodes"][group], ["passed"] * 3),
            "exit_status": 0,
        }
        report = load(path)
        if group not in CLAIMS_SELECTORS:
            kind, cases, verify_observation = claims_observation_contract(group, manifest)
            observations = report.get("observations")
            keys(observations, set(cases), "claims_observation_coverage")
            for node, observation in observations.items():
                verify_observation(node, observation)
            if kind == "tasks_observation":
                verify_task_observation_ids(observations)
            expected["observations"] = observations
        if group == "claims-tools":
            expected["witness_sha256"] = claims_matrix_witnesses(root)
        require(report == expected, "claims_pytest_report")
        reports[group] = digest(path)
    if mode == "final":
        gaps.sort(key=lambda gap: (gap["input"], gap["locator"]))
    matrix = None
    rows_verified = []
    if "claims-tools" in reports and "tools" in verified and installed is not None:
        candidate = load(Path(manifest["replay"]["manifest"]))
        retained = load(originals["tools"] / "export" / "tool-outcomes.json")
        rows_verified = verify_tools_matrix(root, candidate, candidate)
        verify_cumulative_tools_rows(retained["case_index"], rows_verified)
        matrix = {"rows": len(rows_verified), "sha256": projection_digest(rows_verified)}
    if "claims-measure-storage" in reports and "measure" in verified:
        evidence = originals["measure"] / "evidence"
        baseline = read_measure_storage(evidence, load(evidence / "run.json"))["cases"]
        observed = load(root / "pytest-claims-measure-storage.json")["observations"]
        require(all(measure_stable_projection(node, baseline[node]) == measure_stable_projection(node, value)
                    for node, value in observed.items()), "claims_measure_replay_projection")
    projection = {
        "schema": "mcp_protocol_compatibility.v1", "phase": "CLAIMS", "mode": mode,
        "final_disposition": "open", "nonce": manifest["nonce"],
        "verifier_revision": manifest["verifier_revision"], "manifest_sha256": digest(manifest_path),
        "verified_originals": verified, "tasks_owner": tasks, "gaps": gaps,
        "docs": docs, "rows": rows, "reports": reports, "d5": "deferred",
    }
    if installed is not None:
        projection["integrated_wire"] = installed
    if matrix is not None:
        projection["integrated_matrix"] = matrix
    if pmcp_applicability is not None:
        projection["pmcp_applicability"] = pmcp_applicability
    if successor:
        projection["historical_rows"] = historical_rows
        claims_successor.reduce_final(projection, manifest, root, inputs, rows_verified)
    published = root / "compatibility.json"
    if published.exists() or published.is_symlink():
        require(load(published) == projection, "claims_published_inventory")
    return projection


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "preflight",
            "verify",
            "verify-supplement",
            "verify-full",
            "project-full",
            "audit",
            "clean-pytest",
            "pmcp",
            "project",
            "check-storage-original",
            "check-client-original",
            "require-observation",
            "decision",
            "start-measure",
            "verify-task-controls",
            "verify-claims-pmcp",
            "reconcile-integrated",
            "publish-integrated",
            "start-claims",
            "verify-claims-wire",
            "run-claims-replay",
            "finish-claims-group",
        ),
    )
    parser.add_argument("observation", nargs="?", choices=("client-progress.json",))
    parser.add_argument("--phase", choices=(PHASE, "TOOLS", "TASKS", "MEASURE", "CLAIMS"), required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--checkpoint", choices=("before", "after-tools"))
    parser.add_argument("--supplement-gateway-executable", type=Path)
    parser.add_argument("--supplement-gateway-wheel", type=Path)
    parser.add_argument("--mode", choices=("interim", "final"))
    parser.add_argument("--group")
    parser.add_argument("--pytest-status", type=int)
    parser.add_argument("--cleanup-status", type=int)
    args = parser.parse_args()
    try:
        require((args.observation is not None) == (args.command == "require-observation"),
                "observation_selector")
        require((args.mode is not None) == (args.phase == "CLAIMS"), "claims_mode")
        claims_commands = {
            "reconcile-integrated", "publish-integrated", "start-claims", "verify-claims-wire",
            "run-claims-replay", "finish-claims-group",
        }
        require(args.phase == "CLAIMS" or args.command not in claims_commands, "phase_command")
        require(args.phase == "TASKS" or args.command != "verify-claims-pmcp", "phase_command")
        if args.phase == "CLAIMS":
            require(args.command in claims_commands | {"preflight", "clean-pytest"}, "phase_command")
            if args.command == "clean-pytest":
                clean_pytest_scratch(args.root, args.scratch, allow_discard_sink=True)
            elif args.command == "run-claims-replay":
                require(args.mode == "final", "claims_mode")
                manifest = admit_claims(args.manifest, args.root, args.mode)
                run_claims_replay(args.manifest, args.root, manifest)
            elif args.command == "finish-claims-group":
                manifest = load(args.manifest)
                require(args.group in claims_selectors(args.mode, manifest)
                        and args.pytest_status is not None and args.cleanup_status is not None,
                        "claims_group_completion")
                finish_claims_group(args.manifest, args.root, manifest, args.group,
                                    args.pytest_status, args.cleanup_status)
            elif args.command == "verify-claims-wire":
                require(args.mode == "final", "claims_mode")
                verify_wire(args.root, preflight(args.manifest, args.root, "CLAIMS"))
            elif args.command in {"reconcile-integrated", "publish-integrated"}:
                inventory = reconcile_claims(args.manifest, args.root, args.mode)
                if args.command == "publish-integrated":
                    publish(args.root / "compatibility.json", inventory)
                audit_outputs(args.root, private_paths=(args.root, Path.cwd(), args.manifest))
                if args.command == "reconcile-integrated" and inventory["final_disposition"] == "open":
                    print(json.dumps(inventory, sort_keys=True))
                if args.mode == "final":
                    require(inventory["final_disposition"] in {"adopt", "decline"}
                            and not inventory["gaps"], "claims_final_open")
                    if args.command == "publish-integrated":
                        print("CLAIMS compatibility sha256", digest(args.root / "compatibility.json"))
                    else:
                        if __package__:
                            from .claims_successor import verify_integrated_runner
                        else:
                            from claims_successor import verify_integrated_runner
                        verify_integrated_runner(args.root, inventory)
                        print(json.dumps(inventory, sort_keys=True))
            else:
                prepared = reconcile_claims(args.manifest, args.root, args.mode, preflight_only=True)
                if args.command == "start-claims":
                    require(not any(args.root.iterdir()), "claims_root_used")
                    manifest = load(args.manifest)
                    publish(args.root / "driver.started", claims_driver_binding(args.manifest, manifest))
                print("measure-original" if prepared["measure_docs"] else "docs-only")
            return 0
        if args.phase == PHASE:
            require(args.command in {"preflight", "verify", "audit", "clean-pytest"}, "phase_command")
        if args.phase == "MEASURE":
            require(
                args.command not in {"pmcp", "project", "verify-supplement", "verify-full", "project-full"},
                "phase_command",
            )
        if args.phase != "TOOLS" or args.command not in {"verify-supplement", "verify-full", "project-full"}:
            require(args.supplement_gateway_executable is None and args.supplement_gateway_wheel is None,
                    "tools_supplement_gateway_inputs")
        if args.command == "pmcp":
            require(args.phase == "TOOLS" and args.checkpoint is not None, "pmcp_phase")
            private(args.root, directory=True)
            require(args.manifest.parent == args.root, "manifest_location")
            expected = load(args.manifest)
            verify_pmcp_checkpoint(
                args.root / f"pmcp-{args.checkpoint}.json", expected, args.checkpoint,
                require_ingress="gateway_dependencies_sha256" in expected,
            )
        elif args.phase == "TOOLS":
            if args.command == "preflight":
                admit_tools_run(args.manifest, args.root)
                tools_verifier_binding()
            elif args.command == "clean-pytest":
                clean_pytest_scratch(args.root, args.scratch, allow_discard_sink=True)
            elif args.command == "audit":
                require(args.manifest.parent == args.root, "manifest_location")
                audit_outputs(
                    args.root, frozenset({args.manifest}),
                    (args.root, Path(__file__).resolve().parents[1]),
                )
            elif args.command == "project":
                publish(
                    args.root / "tool-outcomes.json", verify_tools_run(args.manifest, args.root)
                )
            elif args.command == "verify":
                observed = verify_tools_run(args.manifest, args.root)
                require(load(args.root / "tool-outcomes.json") == observed, "tools_outcome_projection")
            elif args.command == "verify-supplement":
                verify_tools_run_supplement(
                    args.manifest, args.root,
                    gateway_executable=args.supplement_gateway_executable,
                    gateway_wheel=args.supplement_gateway_wheel,
                )
            elif args.command in {"project-full", "verify-full"}:
                observed = verify_tools_full(
                    args.manifest, args.root,
                    gateway_executable=args.supplement_gateway_executable,
                    gateway_wheel=args.supplement_gateway_wheel,
                )
                projection = args.root / "tool-outcomes.json"
                if args.command == "project-full":
                    publish(projection, observed)
                else:
                    require(load(projection) == observed, "tools_full_outcome_projection")
            else:
                raise ReceiptError("unsupported_tools_command")
        elif args.phase == "TASKS":
            if args.command == "preflight":
                manifest, _ = admit_tasks_run(args.manifest, args.root)
                preflight_collections(args.root, TASKS_SELECTORS, tasks_collection_pins(manifest))
            elif args.command == "verify-claims-pmcp":
                manifest, _ = admit_tasks_run(args.manifest, args.root)
                verify_tasks_collection(args.root, args.manifest, manifest, "pmcp-after-tasks")
                verify_tasks_pmcp(args.root, args.manifest, manifest)
            elif args.command == "verify":
                require(load(args.root / "task-outcomes.json") == verify_tasks_run(
                    args.manifest, args.root,
                ), "tasks_projected_outcomes")
                require(load(args.root / "task-rejecting-controls.json") == tasks_controls_receipt(
                    args.manifest, args.root, TASKS_CONTROL_REJECTIONS,
                ), "tasks_projected_controls")
            elif args.command == "verify-task-controls":
                publish(args.root / "task-rejecting-controls.json",
                        verify_tasks_rejecting_controls(args.manifest, args.root))
            elif args.command == "project":
                observed = verify_tasks_run(args.manifest, args.root, project=True)
                publish(args.root / "task-outcomes.json", observed)
            elif args.command == "clean-pytest":
                clean_pytest_scratch(args.root, args.scratch, allow_discard_sink=True)
            elif args.command == "audit":
                audit_outputs(args.root, frozenset({args.manifest}), (
                    args.root, Path(__file__).resolve().parents[1],
                ))
            else:
                raise ReceiptError("unsupported_tasks_command")
        elif args.command == "clean-pytest":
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
                start_measure(args.root, manifest, measure_note_path(args.root, manifest))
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
                verify_measure_custody(args.root, manifest, measure_note_path(args.root, manifest),
                                       original, client, replay)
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
    scope = " selected suite" if args.phase == "TOOLS" and args.command == "verify" else ""
    print(f"{args.phase} {args.command}{scope} passed")
    return 0


if __name__ == "__main__":
    # Sibling verifiers import the same ReceiptError when invoked as scripts.
    sys.modules.setdefault("protocol_receipts", sys.modules[__name__])
    raise SystemExit(main())
