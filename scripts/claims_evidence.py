"""Read-only intake of original v14 evidence. No collectors run here."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

if __package__:
    from . import collect_mcp_client_progress as collector
    from . import protocol_receipts as r
    from . import validate_mcp_measure_note as notes
else:
    import collect_mcp_client_progress as collector
    import protocol_receipts as r
    import validate_mcp_measure_note as notes

REVIEW_DIR = "docs/status/evidence/v14-claims"
PRODUCT = ("mcp_server", "baml_sdk", "pyproject.toml", "uv.lock")
TOOLS_FILES = {"run.json", "wire-run.json"}
RUNNER_FILES = {"verification/verification.json", "verification/verification.log"}
MEASURE_FILES = RUNNER_FILES | {
    "note.md",
    "evidence/run.json",
    "evidence/storage.started",
    "evidence/driver.started",
    "evidence/client-collection-mode.json",
    "evidence/native-authorization.json",
    "evidence/native-started.json",
    "evidence/client-progress.json",
    "evidence/july-storage.json",
    "evidence/pytest-measure-storage.json",
    "evidence/pytest-measure-controls.json",
    "evidence/pytest-measure-docs.json",
}
PMCP_FILES = RUNNER_FILES | {
    "evidence/run.json",
    "evidence/driver.started",
    "evidence/pmcp-after-tasks.json",
    "evidence/pmcp-after-tasks-pytest.json",
}


def git_json(revision: str, filename: str) -> dict:
    """Read an independently landed record from full, locally available history."""
    r.require(r.is_digest(revision, 40), "claims_review_revision")
    r.claims_git("merge-base", "--is-ancestor", r.TASKS_INVENTORY_REVISION, revision)
    r.claims_git("merge-base", "--is-ancestor", revision, "refs/remotes/origin/main")
    data = r.claims_git("show", f"{revision}:{REVIEW_DIR}/{filename}")
    return json.loads(
        data,
        object_pairs_hook=r._unique_keys,
        parse_constant=lambda _: r.require(False, "nonfinite_value"),
    )


def bound_files(base: Path, expected: dict, names: set[str]) -> dict[str, str]:
    """Check every mandatory body against the reviewed set, including runner inputs."""
    r.private(base, directory=True)
    r.keys(expected, names, "claims_body_inventory")
    for name in sorted(names):
        path = base / name
        r.private(path.parent, directory=True)
        r.require(r.digest(r.private(path)) == expected[name], "claims_body_digest")
    return expected


def timestamp_ns(date: str) -> int:
    """Require an actual instant, independent of the verifier's local timezone."""
    value = datetime.fromisoformat(date)
    r.require(value.tzinfo is not None, "claims_timestamp")
    return int(value.timestamp()) * 10**9 + value.microsecond * 1000


def runner(base: Path, phase: str, *, arguments: tuple[str, ...] = ()) -> tuple[int, int]:
    """Check exact suite, successful exit, sanitized log digest and chronology."""
    r.claims_runner(base, phase, "verification", 0, arguments=arguments)
    record = r.load(base / "verification/verification.json")
    start, end = (timestamp_ns(record[key]) for key in ("started_at", "finished_at"))
    r.require(0 < start < end <= time.time_ns(), "claims_runner_chronology")
    if phase in {"CLAIMS", "TASKS"}:
        r.require(end - start <= 1800 * 10**9, "claims_runner_budget")
    if phase in {"WIRE", "TASKS", "MEASURE", "PROGRESS"}:
        path = base / ("run.json" if phase == "PROGRESS" else "evidence/run.json")
        manifest = r.load(path)
        binding = manifest["binding"] if phase == "PROGRESS" else manifest
        nonce = binding["nonce"]
        digest = r.digest(path)
        marker = f"mcp-phase-run {phase} {nonce} {digest}"
        log = (base / "verification/verification.log").read_text().splitlines()
        r.require(
            binding["phase"] == phase
            and r.is_digest(nonce, 32)
            and record.get("nonce") == nonce
            and record.get("manifest_sha256") == digest
            and [line for line in log if line.startswith("mcp-phase-run ")] == [marker],
            "claims_runner_binding",
        )
    return start, end


def verify_wire_harness(wire: dict) -> None:
    """Recompute the producer's fixture hash from its recorded Git revision."""
    source = r.claims_git("show", f"{wire['verifier_revision']}:scripts/installed_runtime_smoke.py")
    constants = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in {"SOURCE", "COMPARATOR_SOURCE"}
    }
    fixture = [constants.get(name) for name in ("SOURCE", "COMPARATOR_SOURCE")]
    r.require(
        all(isinstance(value, str) and value for value in fixture)
        and wire["fixture_sha256"] == r.projection_digest(fixture)
        and wire["config_sha256"] == r.projection_digest(r.CAPS)
        and wire["caps"] == r.CAPS
        and wire["scenarios"] == {k: list(ids) for k, ids in r.SCENARIOS.items()},
        "claims_wire_harness",
    )


def verifier_python(manifest: dict) -> Path:
    """Reject missing or non-executable retained interpreters before replay."""
    python = Path(manifest["verifier_python"])
    r.require(python.is_file() and os.access(python, os.X_OK), "verifier_python")
    return python


def retained_verifier(manifest: dict) -> None:
    """Check the original editable checkout and locked environment without repairing it."""
    python = verifier_python(manifest)
    environment = python.parent.parent
    urls = list(
        environment.glob("lib/python*/site-packages/index_it_mcp-*.dist-info/direct_url.json")
    )
    r.require(
        python.parent.name == "bin"
        and (environment / "pyvenv.cfg").is_file()
        and len(urls) == 1,
        "claims_verifier_environment",
    )
    project = json.loads(urls[0].read_bytes())
    url = urlparse(project["url"])
    r.require(
        url.scheme == "file" and not url.netloc and project["dir_info"]["editable"] is True,
        "claims_verifier_checkout",
    )
    checkout = Path(unquote(url.path))
    r.require(
        checkout.is_absolute()
        and checkout.is_dir()
        and checkout.resolve() == checkout
        and r.digest(checkout / "uv.lock") == manifest["lock_sha256"],
        "claims_verifier_checkout",
    )
    # Check the historical harness at its own revision. Later CLAIMS modules
    # did not exist when the original MEASURE checkout was qualified.
    phase = (
        "MEASURE"
        if manifest["phase"] == "MEASURE" and manifest["schema"] == "mcp_protocol_run.v2"
        else "WIRE"
    )
    r.verify_checkout(checkout, manifest["verifier_revision"], phase)
    checked = subprocess.run(
        [
            "uv",
            "sync",
            "--offline",
            "--check",
            "--locked",
            "--extra",
            "dev",
            "--python",
            str(python),
        ],
        cwd=checkout,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(environment)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    r.require(checked.returncode == 0, "verifier_locked_environment")


def retained_install(manifest: dict) -> dict:
    """Verify the original retained wheel, install and recorded entrypoint."""
    retained_verifier(manifest)
    install = r.private(Path(manifest["install_root"]), directory=True)
    wheel = r.private(Path(manifest["wheel"]))
    record = r.load(install / "install.json")
    launcher = install / "venv/bin/index-it-mcp"
    r.require(
        wheel.parent == install / "wheel"
        and r.digest(wheel) == manifest["wheel_sha256"]
        and all(
            record[key] == manifest[key]
            for key in ("source_revision", "lock_sha256", "wheel_sha256", "wheel")
        )
        and record["entrypoint"] == str(launcher)
        and launcher.resolve() == launcher
        and r.digest(launcher) == record["entrypoint_sha256"]
        and r.digest(r.private(install / "constraints.txt")) == record["constraints_sha256"]
        and record["dependencies"] == r.verify_install_files(install, record),
        "claims_retained_install",
    )
    source = Path(manifest["source_checkout"])
    r.verify_source(source, manifest)
    clean = subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--", *PRODUCT, "LICENSE"],
        cwd=source,
        timeout=30,
    )
    r.require(clean.returncode == 0, "claims_retained_source")
    r.verify_wheel_and_lock(source, record)
    return record


def qualified_wire(manifest: dict, root: Path) -> None:
    """Bind a newer MEASURE runtime to its own independently accepted WIRE run."""
    reference = manifest["qualified_wire"]
    r.keys(reference, {"root", "review_revision"}, "claims_wire_qualification")
    base = r.private(Path(reference["root"]), directory=True)
    r.require(
        not root.is_relative_to(base) and not base.is_relative_to(root), "claims_wire_qualification"
    )
    record = git_json(reference["review_revision"], "measure-wire.json")
    r.keys(record, {"schema", "receipts"}, "claims_wire_qualification")
    r.require(record["schema"] == "mcp_qualified_wire.v1", "claims_wire_qualification")
    bound_files(
        base,
        record["receipts"],
        RUNNER_FILES
        | {
            "evidence/run.json",
            "evidence/wire.json",
            "evidence/driver.started",
            *(f"evidence/pytest-{group}.json" for group in r.PYTEST_INVOCATIONS),
        },
    )
    evidence = base / "evidence"
    wire = r.load(evidence / "run.json")
    r.validate_run_manifest(wire, "WIRE")
    verify_wire_harness(wire)
    retained_verifier(wire)
    r.verify_source(Path(wire["source_checkout"]), wire)
    r.require(
        wire["phase"] == "WIRE"
        and wire["schema"] == "mcp_protocol_run.v1"
        and wire["nonce"] != manifest["nonce"]
        and wire["scenarios"] == {k: list(ids) for k, ids in r.SCENARIOS.items()}
        and all(
            wire[key] == manifest[key]
            for key in (
                "source_revision",
                "lock_sha256",
                "wheel_sha256",
                "wheel",
                "install_root",
                "caps",
                "platform",
                "owner",
            )
        ),
        "measure_wire_binding",
    )
    r.verify_wire(evidence, wire)
    r.verify_pytest(evidence, wire)
    start, end = runner(base, "WIRE")
    _wire_chronology(evidence, start, end)
    if (root / "storage.started").exists():
        r.require(
            end <= r.private(root / "storage.started").stat().st_mtime_ns, "claims_wire_chronology"
        )


def _wire_chronology(evidence: Path, start: int, end: int) -> None:
    """Follow the WIRE driver order, including both sides of the packaged replay."""
    capture = r.load(evidence / "wire.json")
    # Runner timestamps have microsecond precision. Keep file-to-file comparisons
    # at their original precision and compare the last write at runner precision.
    controls = (evidence / "pytest-controls.json").stat().st_mtime_ns
    r.require(
        start
        <= (evidence / "driver.started").stat().st_mtime_ns
        <= (evidence / "pytest-development.json").stat().st_mtime_ns
        <= (evidence / "pytest-documentation.json").stat().st_mtime_ns
        <= capture["started_ns"]
        < capture["started_ns"] + capture["elapsed_ns"]
        <= (evidence / "wire.json").stat().st_mtime_ns
        <= controls
        and controls // 1000 <= end // 1000
        and capture["elapsed_ns"] <= 300 * 10**9,
        "claims_wire_chronology",
    )


def tools_custody(base: Path, historical: Path, before: Path, admission: dict) -> dict:
    """Reconcile original manifests, ordinary checkpoints and the repaired full matrix."""
    r.require(
        admission
        == {
            "interface": "IF-0-TOOLS-1",
            "disposition": "accepted",
            "reviewed_revision": r.TASKS_QUALIFIED_TOOLS,
            "landed_revision": r.TASKS_LANDED_TOOLS,
            "tree": r.TASKS_TOOLS_TREE,
            "case_index_sha256": r.TASKS_TOOLS_CASES,
            "timing_exception": "9071a7cc_dispatch_controls_only",
            "before_sha256": r.TOOLS_ORIGINAL_BEFORE_SHA256,
            "retrospective_sha256": r.TOOLS_RETROSPECTIVE_BASELINE_SHA256,
        },
        "claims_tools_landing_decision",
    )
    export = historical / "export"
    run_path = base / "run.json"
    run = r.load(run_path)
    wire = r.load(base / "wire-run.json")
    r.validate_run_manifest(wire, "WIRE")
    verify_wire_harness(wire)
    suite = r.load(export / "tools-pytest.json")
    outcomes = r.load(export / "tool-outcomes.json")
    r.keys(
        run,
        {
            "schema",
            "candidate_wire_manifest",
            "candidate_wire_sha256",
            "before_receipt",
            "before_sha256",
            "before_identity",
            "gateway_executable",
            "gateway_wheel",
            "gateway_wheel_sha256",
        },
        "claims_tools_manifest",
    )
    r.keys(
        suite,
        {
            "schema",
            "manifest_sha256",
            "binding",
            "exit_status",
            "collected",
            "cases",
            "witness_sha256",
        },
        "claims_tools_full_suite",
    )
    original = r.verify_pmcp_checkpoint(before, run["before_identity"], "before")
    ordinary = r.load(export / "pmcp-after-tools.json")
    r.require(
        run["schema"] == "mcp_protocol_tools_run.v1"
        and run["before_sha256"] == r.digest(before) == r.TOOLS_ORIGINAL_BEFORE_SHA256
        and run["candidate_wire_sha256"] == r.digest(export / "wire.json")
        and run["gateway_wheel_sha256"] == original["gateway_wheel_sha256"]
        and wire["schema"] == "mcp_protocol_run.v1"
        and wire["phase"] == "WIRE"
        and wire["source_revision"] == wire["verifier_revision"] == r.TASKS_QUALIFIED_TOOLS
        and wire["wheel_sha256"] == outcomes["wheel_sha256"]
        and wire["lock_sha256"] == original["lock_sha256"]
        and r.binding(wire) == r.load(export / "wire.json")["binding"],
        "claims_tools_manifest",
    )
    r.require(
        suite["manifest_sha256"] == r.digest(run_path)
        and suite["schema"] == "mcp_protocol_tools_pytest.v2"
        and suite["binding"]
        == {
            "revision": r.TASKS_QUALIFIED_TOOLS,
            # Recomputed over the #172 verifier files at the landed tree.
            "files_sha256": "87930f27788f78096c85f49b19d353dd735fd3ae792c311f740c1f124c54e3d1",
            "invocation_sha256": r.projection_digest(r.PYTEST_OPTIONS + r.TOOLS_SELECTORS),
        }
        and type(suite["exit_status"]) is int
        and suite["exit_status"] == 0
        and suite["collected"] == sorted(set(suite["collected"]))
        and set(node.split("::", 1)[0] for node in suite["collected"]) == set(r.TOOLS_SELECTORS)
        and r.TOOLS_REQUIRED_NODES.issubset(suite["collected"])
        and suite["cases"]
        == dict.fromkeys(
            r.TOOLS_REQUIRED_NODES, dict.fromkeys(("setup", "call", "teardown"), "passed")
        )
        and suite["witness_sha256"] == outcomes["witness_sha256"]
        and set(suite["witness_sha256"]) == set(r.TOOLS_NODE_WITNESSES.values()),
        "claims_tools_full_suite",
    )
    for key, name in (
        ("after_tools", "pmcp-after-tools.json"),
        ("retrospective", "pmcp-supplement-before.json"),
    ):
        r.require(
            r.digest(export / name) == r.TASKS_UPSTREAM_INPUTS[key], "claims_tools_checkpoint"
        )
    r.require(
        ordinary["schema"] == "mcp_protocol_pmcp.v2"
        and ordinary["gateway_dependencies_sha256"] == r.TOOLS_ORIGINAL_GATEWAY_DEPENDENCIES_SHA256
        and all(
            original["sessions"][name]["cases"] == session["cases"]
            for name, session in ordinary["sessions"].items()
        ),
        "claims_tools_checkpoint",
    )
    # Ordinary receipts have no capture timestamp. Their immutable digests,
    # not a recreated timestamp, tie them to the documented job chronology.
    supplement = r.load(export / "pmcp-supplement-before.json")
    r.require(
        timestamp_ns(supplement["observed_at"]) == timestamp_ns("2026-12-02T21:31:22.628254Z"),
        "claims_tools_retrospective_time",
    )
    retained_install(wire)
    r.require(
        r.verify_tools_matrix(export, wire, wire) == outcomes["case_index"],
        "claims_tools_full_projection",
    )
    return {
        "manifest_sha256": r.digest(run_path),
        "wire_manifest_sha256": r.digest(base / "wire-run.json"),
        "decision": admission,
        "runner_sha256": r.digest(export / "verification.json"),
    }


def pmcp_checkpoint(base: Path, candidate: dict) -> dict:
    """Revalidate the dedicated TASKS invocation and original gateway observations."""
    root = base / "evidence"
    path = root / "run.json"
    manifest = r.load(path)
    r.require(
        manifest["phase"] == "TASKS"
        and manifest["schema"] == "mcp_protocol_run.v2"
        and manifest["nonce"] != candidate["nonce"]
        and all(
            manifest[key] == candidate[key]
            for key in (
                "verifier_revision",
                "source_revision",
                "lock_sha256",
                "wheel_sha256",
                "platform",
                "owner",
                "verifier_python",
                "install_root",
                "wheel",
            )
        ),
        "claims_pmcp_candidate",
    )
    env = r.claims_replay_environment(path, manifest)
    env.update(
        MCP_PROTOCOL_PHASE="TASKS",
        MCP_PROTOCOL_CHECKPOINT="after-tasks",
        MCP_TASKS_RUN_MANIFEST=str(path),
        MCP_TASKS_EVIDENCE_ROOT=str(root),
    )
    # The ordinary admission reads the exact interpreter, gateway and installed
    # dependencies in the child. Never rerun a gateway observation on intake.
    status = subprocess.run(
        [
            sys.executable,
            str(Path(r.__file__)),
            "verify-claims-pmcp",
            "--phase",
            "TASKS",
            "--root",
            str(root),
            "--manifest",
            str(path),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=120,
    )
    r.require(status.returncode == 0, "claims_pmcp_checkpoint")
    argv = r.load(base / "verification/verification.json")["suite"]["argv"]
    arguments = ("--pmcp-after-tasks",) if argv[-1:] == ["--pmcp-after-tasks"] else ()
    start, end = runner(base, "TASKS", arguments=arguments)
    checkpoint = root / "pmcp-after-tasks.json"
    elapsed = r.load(checkpoint)["elapsed_ns"]
    marker = (root / "driver.started").stat().st_mtime_ns
    report = (root / "pmcp-after-tasks-pytest.json").stat().st_mtime_ns
    r.require(
        type(elapsed) is int
        and start <= marker < marker + elapsed <= checkpoint.stat().st_mtime_ns <= report
        and report // 1000 <= end // 1000,
        "claims_pmcp_chronology",
    )
    return {
        "binding": r.binding(manifest),
        "receipt_sha256": r.digest(root / "pmcp-after-tasks.json"),
        "completed_ns": end,
    }


def measure_original(base: Path, candidate: dict, approval: str) -> tuple[dict, dict]:
    """Verify a separate native run with original controls, note, custody and replay."""
    root = base / "evidence"
    manifest = r.load(root / "run.json")
    r.validate_run_manifest(manifest, "MEASURE")
    verifier_python(manifest)
    r.keys(manifest["measure"], {"accepted_wire", "client", "reference", "operation", "authority"})
    r.require(
        manifest["phase"] == "MEASURE"
        and manifest["owner"] == candidate["owner"]
        and manifest["platform"] == candidate["platform"]
        and manifest["caps"] == r.CAPS
        and manifest["scenarios"] == {"measure_storage": list(r.MEASURE_CASES)}
        and manifest["authority"] == "disposable_local_fixture"
        and manifest["measure"]["client"] == "Claude Code"
        and manifest["measure"]["reference"] == "Consiliency/Code-Index-MCP"
        and manifest["measure"]["operation"] == "whole_repository_reindex"
        and manifest["measure"]["authority"]
        == {
            "client_usd": 0,
            "indexer_usd": 0,
            "native_invocation": False,
        }
        and r.is_digest(manifest["nonce"], 32)
        and manifest["nonce"] != candidate["nonce"]
        and r.is_digest(approval)
        and r.digest(root / "native-authorization.json") == approval,
        "claims_measure_identity",
    )
    revision = manifest["verifier_revision"]
    source = manifest["source_revision"]
    r.require(r.is_digest(revision, 40) and r.is_digest(source, 40), "claims_measure_revision")
    accepted = r.private(Path(manifest["measure"]["accepted_wire"]))
    r.require(r.digest(accepted) == r.ACCEPTED_WIRE_SHA256, "measure_wire_digest")
    r.require(r.load(accepted)["schema"] == "mcp_protocol_wire.v1", "wire_schema")
    if manifest["schema"] == "mcp_protocol_run.v2":
        qualified_wire(manifest, root)
    else:
        historical = r.load(accepted)
        r.require(
            manifest["schema"] == "mcp_protocol_run.v1"
            and all(
                historical["binding"][key] == manifest[key]
                for key in ("source_revision", "lock_sha256", "wheel_sha256")
            ),
            "measure_wire_binding",
        )
    r.claims_git("merge-base", "--is-ancestor", revision, candidate["source_revision"])
    r.require(
        not r.claims_git("diff", "--name-only", source, revision, "--", *PRODUCT)
        and manifest["lock_sha256"]
        == hashlib.sha256(r.claims_git("show", f"{source}:uv.lock")).hexdigest()
        and all(
            manifest[key] == hashlib.sha256(r.claims_git("show", f"{revision}:{path}")).hexdigest()
            for key, path in (
                ("config_sha256", "scripts/check_mcp_protocol_phase.sh"),
                ("fixture_sha256", "tests/test_mcp_sync_cancellation.py"),
            )
        ),
        "claims_measure_runtime",
    )
    retained_install(manifest)
    original = r.read_measure_storage(root, manifest)
    replay = r.read_measure_storage(root, manifest, replay=True)
    client = r.read_client_original(root, manifest)
    r.verify_measure_controls(root, manifest)
    r.verify_measure_custody(root, manifest, base / "note.md", original, client, replay)
    notes.validate_snapshot(base / "note.md", root, manifest)
    r.require(
        all(
            r.measure_stable_projection(node, value)
            == r.measure_stable_projection(node, replay["cases"][node])
            for node, value in original["cases"].items()
        ),
        "measure_replay_projection",
    )
    start, end = runner(base, "MEASURE")
    started_ns = r.load(root / "native-started.json")["started_ns"]
    mode = (root / r.CLIENT_MODE).stat().st_mtime_ns
    docs = (root / "pytest-measure-docs.json").stat().st_mtime_ns
    r.require(
        (root / "native-authorization.json").stat().st_mtime_ns <= mode
        and (root / "storage.started").stat().st_mtime_ns
        <= original["captured_ns"]
        <= (root / "july-storage.json").stat().st_mtime_ns
        <= mode
        <= started_ns
        <= (root / "native-started.json").stat().st_mtime_ns
        <= client["collected_ns"]
        <= (root / "client-progress.json").stat().st_mtime_ns
        <= (base / "note.md").stat().st_mtime_ns
        <= start
        <= r.load(root / "driver.started")["started_ns"]
        <= (root / "driver.started").stat().st_mtime_ns
        <= replay["captured_ns"]
        <= (root / "pytest-measure-storage.json").stat().st_mtime_ns
        <= (root / "pytest-measure-controls.json").stat().st_mtime_ns
        <= docs
        and docs // 1000 <= end // 1000,
        "claims_measure_chronology",
    )
    scope = r.claims_measured_scope(client, manifest)
    r.require(
        scope is not None and client["authorization_sha256"] == approval, "claims_measure_open"
    )
    baseline = client["runs"]["baseline"]
    native, work = baseline["native"], baseline["work"]
    auth = r.load(root / "native-authorization.json")
    r.require(
        auth["client_sha256"] != auth["observer_sha256"]
        and all(
            run["july_discovery"] and run["july_status"] and not run["legacy"]
            for run in client["runs"].values()
        )
        and native["deadline_mode"] == "normal",
        "claims_native_july",
    )
    tokens = set()
    for run in client["runs"].values():
        observed = run["native"]
        collector.verify_progress(run)
        if run["work"]:
            r.require(
                (
                    (observed["visible"] != "advance" and observed["reset"] != "observed")
                    if run["work"]["token_type"] is None
                    else observed["token_path"] == "available"
                    and observed["visible"] != "unobserved"
                    and observed["reset"] != "unobserved"
                ),
                "claims_token_path",
            )
            token = observed["token_sha256"]
            if token is not None:
                r.require(token not in tokens, "native_token_reused")
                tokens.add(token)
    elapsed = sum(run["native"]["elapsed_ms"] for run in client["runs"].values())
    r.require(
        started_ns + elapsed * 1_000_000
        <= client["collected_ns"] + 1_000_000 * len(client["runs"]),
        "claims_native_chronology",
    )
    usage = collector.capture_usage(client["runs"], client["collected_ns"] - started_ns)
    return {
        "d4_usage": usage,
        "approval": auth["approval"],
        "scope": scope,
        "binding": r.binding(manifest),
        "native_identity": {
            "client_sha256": auth["client_sha256"],
            "observer_sha256": auth["observer_sha256"],
            "argv_sha256": r.projection_digest(auth["client_argv"]),
        },
        "receipt_sha256": r.digest(root / "client-progress.json"),
        "collected_ns": client["collected_ns"],
        "completed_ns": end,
        "token_type": work["token_type"],
        "writer_duration_ms": collector.writer_duration_ms(work),
        "outcome": native["outcome"],
        "elapsed_ms": native["elapsed_ms"],
        "observations": {
            label: {
                key: run["native"][key]
                for key in ("outcome", "elapsed_ms", "visible", "reset", "token_path")
            }
            for label, run in client["runs"].items()
            if run["work"] is not None
        },
    }, client
