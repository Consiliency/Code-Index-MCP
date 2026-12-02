#!/usr/bin/env python3
"""Collect isolated, explicitly authorized client progress observations."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

if __package__:
    from . import protocol_receipts as receipts
    from .installed_runtime_smoke import environment
else:
    import protocol_receipts as receipts
    from installed_runtime_smoke import environment


REFERENCE_REVISION = "bcc0f6039aa5bab4e359a2514aaf7be8e815654c"
LAUNCHER = Path(__file__).with_name("mcp_client_measurement_server.py").resolve()
CLIENT_PROJECTION = "fixture_allowlist_v1"
MISSING = {
    "july_status_unavailable": "successful_native_july_discovery_and_status_call",
    "legacy_only": "client_with_native_july_support",
    "native_observer_unavailable": "independent_native_status_and_deadline_observer",
    "writer_unobserved": "settled_attributable_writer_and_fresh_reader",
    "comparison_inconclusive": "matched_native_status_and_deadline_observations",
    "native_run_interrupted": "review_client_and_backend_settlement_before_a_new_run",
}


def authorization(root: Path, manifest: dict) -> dict | None:
    path = root / "native-authorization.json"
    if not path.exists() and not path.is_symlink():
        return None
    value = receipts.load(path)
    receipts.keys(
        value,
        {
            "schema",
            "binding",
            "approval",
            "client",
            "client_sha256",
            "version",
            "observer",
            "observer_sha256",
            "client_argv",
            "model_authority",
            "client_usd",
            "indexer_usd",
            "launcher_sha256",
        },
    )
    receipts.require(
        value["schema"] == "mcp_measure_native_authorization.v1"
        and value["binding"] == receipts.binding(manifest)
        and receipts.is_digest(value["approval"])
        and value["model_authority"] == "approved_subscription_fixture_only"
        and value["launcher_sha256"] == receipts.digest(LAUNCHER)
        and type(value["client_usd"]) is int
        and value["client_usd"] == 0
        and type(value["indexer_usd"]) is int
        and value["indexer_usd"] == 0
        and type(value["version"]) is str
        and parse_version(f"{value['version']} (Claude Code)") == value["version"],
        "native_authority",
    )
    for component in ("client", "observer"):
        executable = Path(value[component])
        receipts.require(
            executable.is_absolute()
            and executable.resolve() == executable
            and executable.is_file()
            and os.access(executable, os.X_OK)
            and receipts.digest(executable) == value[f"{component}_sha256"],
            "native_executable",
        )
    argv = value["client_argv"]
    receipts.require(
        type(argv) is list
        and len(argv) <= 20
        and all(type(arg) is str and len(arg) <= 200 for arg in argv),
        "native_argv",
    )
    return value


def native_observation(path: Path) -> dict:
    """Read the pinned native observer's independent, metadata-only projection."""
    return verify_native_observation(receipts.load(path))


def verify_native_observation(value: dict) -> dict:
    receipts.keys(
        value,
        {
            "schema",
            "version",
            "arm_id",
            "call_sha256",
            "call_ordinal",
            "default_timeout_ms",
            "effective_timeout_ms",
            "deadline_mode",
            "elapsed_ms",
            "outcome",
            "visible",
            "reset",
            "token_path",
            "client_usd",
        },
    )
    receipts.require(
        value["schema"] == "mcp_measure_native_observer.v2"
        and receipts.is_digest(value["arm_id"])
        and (value["call_sha256"] is None or receipts.is_digest(value["call_sha256"]))
        and type(value["version"]) is str
        and parse_version(f"{value['version']} (Claude Code)") == value["version"]
        and value["deadline_mode"] in ("normal", "shortened", "unobserved")
        and value["outcome"] in ("completed", "timeout", "unobserved")
        and value["visible"] in ("advance", "none", "unobserved")
        and value["reset"] in ("observed", "unchanged", "unobserved")
        and value["token_path"] in ("available", "unavailable", "unobserved")
        and type(value["client_usd"]) is int
        and value["client_usd"] == 0,
        "native_observation",
    )
    for key in ("call_ordinal", "default_timeout_ms", "effective_timeout_ms", "elapsed_ms"):
        receipts.require(
            value[key] is None or (type(value[key]) is int and value[key] > 0),
            "native_timing",
        )
    return value


def backend_observation(path: Path, arm: str) -> dict:
    value = receipts.load(path)
    receipts.keys(
        value,
        {
            "schema",
            "arm",
            "arm_id",
            "launcher_sha256",
            "installed_module_sha256",
            "requests",
            "july_discovery",
            "july_status",
            "legacy",
            "client_projection",
        },
    )
    receipts.require(
        value["schema"] == "mcp_measurement_backend.v3"
        and receipts.is_digest(value["arm_id"])
        and value["client_projection"] == CLIENT_PROJECTION
        and value["arm"] == arm
        and value["launcher_sha256"] == receipts.digest(LAUNCHER)
        and receipts.is_digest(value["installed_module_sha256"])
        and all(type(value[key]) is bool for key in ("july_discovery", "july_status", "legacy"))
        and (not value["july_status"] or value["july_discovery"]),
        "backend_observation",
    )
    requests = value["requests"]
    receipts.require(type(requests) is list and len(requests) <= 1, "native_request_inventory")
    for work in requests:
        verify_backend_work(work, arm)
    return value


def verify_backend_work(work: dict, arm: str) -> None:
    receipts.keys(
        work,
        {
            "ordinal",
            "call_sha256",
            "token_type",
            "token_zero",
            "staged_files",
            "stage_sha256",
            "stage_published",
            "published_generation_sha256",
            "writer_started_ns",
            "writer_settled_ns",
            "writer_success",
            "cancelled",
            "synthetic_updates",
            "fresh_rows",
            "fresh_generation_sha256",
            "fresh_attributed_rows",
        },
    )
    receipts.require(
        type(work["ordinal"]) is int
        and work["ordinal"] == 1
        and work["token_type"] in (None, "int", "str")
        and type(work["token_zero"]) is bool
        and (not work["token_zero"] or work["token_type"] == "int")
        and receipts.is_digest(work["call_sha256"])
        and all(
            work[key] is None or receipts.is_digest(work[key])
            for key in ("stage_sha256", "published_generation_sha256", "fresh_generation_sha256")
        )
        and all(
            type(work[key]) is bool for key in ("stage_published", "writer_success", "cancelled")
        )
        and all(
            type(work[key]) is int and work[key] >= 0
            for key in ("staged_files", "synthetic_updates", "fresh_rows", "fresh_attributed_rows")
        )
        and all(
            work[key] is None or (type(work[key]) is int and work[key] > 0)
            for key in ("writer_started_ns", "writer_settled_ns")
        )
        and work["synthetic_updates"] <= work["staged_files"]
        and (
            not work["synthetic_updates"] or (arm == "emitting" and work["token_type"] is not None)
        ),
        "backend_work",
    )
    stage = work["stage_sha256"]
    published = work["published_generation_sha256"]
    started, finished = work["writer_started_ns"], work["writer_settled_ns"]
    receipts.require(
        bool(work["staged_files"]) == (stage is not None)
        and work["stage_published"] == (stage is not None and stage == published)
        and work["fresh_attributed_rows"] <= min(work["fresh_rows"], work["staged_files"])
        and (not work["fresh_rows"] or work["fresh_generation_sha256"] is not None)
        and (finished is None or (started is not None and finished > started))
        and (not work["writer_success"] or finished is not None)
        and (
            published is None
            or (
                published == work["fresh_generation_sha256"]
                and (stage is None or stage == published)
                and work["staged_files"] == work["fresh_rows"] == work["fresh_attributed_rows"]
            )
        ),
        "backend_publication",
    )


def verify_call_binding(run: dict, label: str) -> None:
    native, work = run["native"], run["work"]
    receipts.require(
        receipts.is_digest(run["arm_id"])
        and native["arm_id"] == run["arm_id"]
        and (
            (work is None and native["call_sha256"] is None)
            or (
                label != "feasibility"
                and work is not None
                and native["call_sha256"] == work["call_sha256"]
                and native["call_ordinal"] == work["ordinal"]
            )
        ),
        "native_run_binding",
    )


def settled(run: dict) -> bool:
    work = run.get("work")
    return bool(
        run["july_status"]
        and work
        and work["writer_success"] is True
        and work["stage_published"] is True
        and work["stage_sha256"] is not None
        and work["staged_files"] > 0
        and work["staged_files"] == work["fresh_rows"] == work["fresh_attributed_rows"]
        and work["stage_sha256"] == work["fresh_generation_sha256"]
        and type(work["writer_started_ns"]) is int
        and type(work["writer_settled_ns"]) is int
        and work["writer_settled_ns"] > work["writer_started_ns"]
        and work["ordinal"] == run["native"]["call_ordinal"]
    )


def writer_duration_ms(work: dict) -> float:
    return (work["writer_settled_ns"] - work["writer_started_ns"]) / 1_000_000


def consistent_completion(run: dict) -> bool:
    native, work = run["native"], run["work"]
    if native["outcome"] != "completed" or work is None:
        return True
    if work["cancelled"]:
        return False
    elapsed = native["elapsed_ms"]
    started, finished = work["writer_started_ns"], work["writer_settled_ns"]
    # The observer reports whole milliseconds. Allow one tick for quantization.
    return (
        elapsed is not None
        and started is not None
        and finished is not None
        and finished - started <= (elapsed + 1) * 1_000_000
    )


def probe_required(run: dict) -> bool:
    if not settled(run):
        return False
    native, work = run["native"], run["work"]
    deadline = native["effective_timeout_ms"]
    return bool(
        work["token_type"] is not None or native["outcome"] == "timeout"
        or (
            deadline and native["outcome"] == "completed"
            and max(writer_duration_ms(work), native["elapsed_ms"] or 0) >= deadline
        )
    )


def decision(baseline: dict, probe: dict | None) -> tuple[str, str]:
    if not consistent_completion(baseline) or (probe is not None and not consistent_completion(probe)):
        return "open", "comparison_inconclusive"
    if not settled(baseline):
        return "open", "writer_unobserved"
    native, work = baseline["native"], baseline["work"]
    deadline = native["effective_timeout_ms"]
    if (
        not native["default_timeout_ms"]
        or not deadline
        or not native["elapsed_ms"]
        or native["deadline_mode"] != "normal"
    ):
        return "open", "native_observer_unavailable"
    if native["outcome"] == "timeout" and native["elapsed_ms"] < deadline:
        return "open", "comparison_inconclusive"
    token = work["token_type"]
    duration = writer_duration_ms(work)
    if (
        token is None
        and native["outcome"] == "completed"
        and max(duration, native["elapsed_ms"]) < deadline
    ):
        return "decline", "short_tokenless_completion"
    if probe is None or not settled(probe):
        return "open", "comparison_inconclusive"
    other, other_work = probe["native"], probe["work"]
    if (
        baseline["fixture"] != probe["fixture"]
        or baseline["arm"] != "suppressed"
        or probe["arm"] != ("emitting" if token is not None else "suppressed")
        or token != other_work["token_type"]
        or work["staged_files"] != other_work["staged_files"]
        or work["fresh_rows"] != other_work["fresh_rows"]
        or not other["elapsed_ms"]
        or (other["outcome"] == "timeout" and other["elapsed_ms"] < deadline)
        or any(
            native[key] != other[key]
            for key in ("version", "default_timeout_ms", "effective_timeout_ms", "deadline_mode")
        )
        or native["outcome"] == "unobserved"
        or other["outcome"] == "unobserved"
    ):
        return "open", "comparison_inconclusive"
    if token is None:
        if (
            native["outcome"] == other["outcome"] == "timeout"
            and native["token_path"] == other["token_path"] == "unavailable"
            and native["visible"] == other["visible"] == "none"
            and native["reset"] == other["reset"] == "unchanged"
        ):
            return "decline", "tokenless_timeout_without_native_path"
        return "open", "comparison_inconclusive"
    if not other_work["synthetic_updates"] or work["synthetic_updates"]:
        return "open", "comparison_inconclusive"
    if native["visible"] == "none" and other["visible"] == "advance":
        return "adopt", "native_visible_advance"
    if (
        native["outcome"] == "timeout"
        and other["outcome"] == "completed"
        and other["reset"] == "observed"
        and other["elapsed_ms"] >= deadline
    ):
        return "adopt", "native_deadline_mitigation"
    if (
        native["visible"] == other["visible"] == "none"
        and native["reset"] == other["reset"] == "unchanged"
    ):
        if native["outcome"] == other["outcome"]:
            return "decline", "no_native_benefit"
    return "open", "comparison_inconclusive"


def run_arm(root: Path, manifest: dict, auth: dict, label: str, arm: str) -> dict:
    """Run the pinned observer with a strict fixture config and private outputs."""
    home = Path(tempfile.mkdtemp(prefix=f"{label}-", dir=root))
    retained = False
    try:
        return observe_arm(home, manifest, auth, label, arm)
    except ObserverDrainError:
        retained = True
        raise
    finally:
        if not retained:
            shutil.rmtree(home)


def fixture_identity(manifest: dict) -> tuple[str, str]:
    """Derive fixture and module identity from the admitted wheel."""
    with zipfile.ZipFile(manifest["wheel"]) as wheel:
        module = hashlib.sha256(wheel.read("mcp_server/cli/stdio_runner.py")).hexdigest()
    fixture = receipts.projection_digest(
        {
            "revision": REFERENCE_REVISION,
            "wheel": manifest["wheel_sha256"],
            "launcher": receipts.digest(LAUNCHER),
            "module": module,
            "profile": "lexical_only",
            "branch": "main",
            "initial_generation": None,
        }
    )
    return fixture, module


def observe_arm(home: Path, manifest: dict, auth: dict, label: str, arm: str) -> dict:
    arm_key = secrets.token_hex(32)
    arm_id = hashlib.sha256(bytes.fromhex(arm_key)).hexdigest()
    project = home / "project"
    project.mkdir(mode=0o700)
    (project / "mcp_server.log").symlink_to(os.devnull)
    target = home / "measure-fixture"
    install = Path(manifest["install_root"])
    python = str(install / "venv/bin/python")
    env = environment(home)
    for key in (
        "MCP_METRICS_PORT",
        "JWT_SECRET_KEY",
        "DEFAULT_ADMIN_PASSWORD",
        "DEFAULT_ADMIN_EMAIL",
    ):
        env.pop(key, None)
    env.update(
        {
            "MCP_DEPLOYMENT_PROFILE": "lexical_only",
            "MCP_WORKSPACE_ROOT": str(target),
            "MCP_MAX_PLUGIN_WORKERS": "2",
            "MCP_MAX_MEMORY_MB": "512",
            "PYTHON_DOTENV_DISABLED": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "OMP_NUM_THREADS": "2",
            "OPENBLAS_NUM_THREADS": "2",
            "RAYON_NUM_THREADS": "2",
        }
    )

    def quiet(argv: list[str], timeout: int, *, cwd: Path = project) -> None:
        subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
            umask=0o077,
        )

    quiet(
        ["git", "clone", "--no-local", "--no-checkout", manifest["source_checkout"], str(target)],
        90,
    )
    quiet(["git", "checkout", "-B", "main", REFERENCE_REVISION], 30, cwd=target)
    quiet(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        10,
        cwd=target,
    )
    quiet(
        [
            python,
            "-I",
            "-c",
            "from mcp_server.storage.repository_registry import RepositoryRegistry; "
            "import sys; from pathlib import Path; "
            "r=RepositoryRegistry(Path(sys.argv[1])); "
            "r.register_repository(sys.argv[2], auto_sync=False, artifact_enabled=False)",
            str(home / "registry.json"),
            str(target),
        ],
        30,
    )
    config = home / "fixture-mcp.json"
    args = [
        "-I",
        str(LAUNCHER),
        "--arm",
        arm,
        "--registry",
        str(home / "registry.json"),
        "--repository",
        "measure-fixture",
        "--report",
        str(home / "backend.json"),
        "--require-status",
        "--arm-key",
        arm_key,
    ]
    if label == "feasibility":
        args.append("--status-only")
    receipts.publish(
        config,
        {
            "mcpServers": {
                "measure": {
                    "type": "stdio",
                    "command": python,
                    "args": args,
                    "env": env,
                }
            }
        },
    )
    observer_input = home / "observer-input.json"
    receipts.publish(
        observer_input,
        {
            "client": auth["client"],
            "version": auth["version"],
            "argv": [*auth["client_argv"], "--strict-mcp-config", "--mcp-config", str(config)],
            "operations": ["get_status"] if label == "feasibility" else ["get_status", "reindex"],
            "repository": "measure-fixture",
            "arm_key": arm_key,
            "arm_id": arm_id,
            "output": str(home / "native.json"),
            "model_authority": auth["model_authority"],
            "client_usd": auth["client_usd"],
        },
    )
    # The reviewed observer owns native UI/settings interpretation and process
    # tree drain. It receives a deadline separately from the client's settings.
    env["CLAUDE_CONFIG_DIR"] = env["HOME"]
    Path(env["HOME"]).mkdir(mode=0o700)
    budget = 300 if label == "feasibility" else 1200
    observer_env = {
        "PATH": os.defpath,
        "HOME": env["HOME"],
        "CLAUDE_CONFIG_DIR": env["CLAUDE_CONFIG_DIR"],
        "XDG_CONFIG_HOME": env["XDG_CONFIG_HOME"],
    }
    process = subprocess.Popen(
        [auth["observer"], str(observer_input), str(budget)],
        cwd=project,
        env=observer_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        umask=0o077,
    )
    try:
        status = process.wait(timeout=budget + 300)
    finally:
        if not drain_observer_group(process):
            raise subprocess.SubprocessError("observer_process_group_not_drained")
    if status:
        raise subprocess.CalledProcessError(status, auth["observer"])
    native = native_observation(home / "native.json")
    backend = backend_observation(home / "backend.json", arm)
    fixture, module = fixture_identity(manifest)
    receipts.require(
        native["version"] == auth["version"] and backend["installed_module_sha256"] == module
        and backend["arm_id"] == arm_id,
        "native_run_binding",
    )
    work = backend["requests"]
    run = {
        "arm": arm,
        "arm_id": arm_id,
        "fixture": fixture,
        "july_discovery": backend["july_discovery"],
        "july_status": backend["july_status"],
        "legacy": backend["legacy"],
        "client_projection": backend["client_projection"],
        "native": native,
        "work": work[0] if work else None,
    }
    verify_call_binding(run, label)
    receipts.require(consistent_completion(run), "measure_native_completion")
    return run


def drain_observer_group(process: subprocess.Popen) -> bool:
    """Wait for the process group, including survivors of a reaped leader."""
    def signal_group(sig: int) -> bool:
        process.poll()
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return False
        except OSError as exc:
            raise ObserverDrainError("observer_process_group_exit_unverified") from exc
        return True

    for sig, grace in ((signal.SIGTERM, 15), (signal.SIGKILL, 5)):
        if not signal_group(sig):
            return sig == signal.SIGTERM
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if not signal_group(0):
                return False
            time.sleep(0.05)
    if not signal_group(0):
        return False
    raise ObserverDrainError("observer_process_group_exit_unverified")


class ObserverDrainError(subprocess.SubprocessError):
    """The fixture must be retained because process-tree exit is unverified."""


def feasibility_blocker(run: dict) -> str | None:
    if not run["july_discovery"] or not run["july_status"]:
        return "legacy_only" if run["legacy"] else "july_status_unavailable"
    native = run["native"]
    if (
        run["work"] is not None
        or native["outcome"] != "completed"
        or native["visible"] == "unobserved"
        or native["deadline_mode"] != "normal"
        or not all(
            native[key] for key in ("default_timeout_ms", "effective_timeout_ms", "elapsed_ms")
        )
    ):
        return "native_observer_unavailable"
    return None


def collect_native(root: Path, manifest: dict, auth: dict) -> dict:
    runs: dict[str, dict] = {}
    disposition, reason = "open", "native_run_interrupted"
    try:
        cheap = runs["feasibility"] = run_arm(root, manifest, auth, "feasibility", "suppressed")
        blocker = feasibility_blocker(cheap)
        if blocker is not None:
            reason = blocker
        else:
            baseline = runs["baseline"] = run_arm(root, manifest, auth, "baseline", "suppressed")
            probe = None
            if probe_required(baseline):
                token = baseline["work"]["token_type"]
                arm = "emitting" if token is not None else "suppressed"
                probe = runs["probe"] = run_arm(root, manifest, auth, "probe", arm)
            if baseline["july_status"]:
                disposition, reason = decision(baseline, probe)
            else:
                reason = "july_status_unavailable"
    except subprocess.SubprocessError, OSError, receipts.ReceiptError, ValueError, TypeError, KeyError:
        pass
    return {
        "schema": "mcp_protocol_client_progress.v2",
        "binding": receipts.binding(manifest),
        "storage_sha256": receipts.digest(root / "july-storage.json"),
        "collected_ns": time.time_ns(),
        "client": manifest["measure"]["client"],
        "reference": manifest["measure"]["reference"],
        "operation": manifest["measure"]["operation"],
        "version": auth["version"],
        "evidence_kind": (
            "named_client_instrumented_backend"
            if "baseline" in runs
            else "native_feasibility_attempt"
        ),
        "authorization_sha256": receipts.digest(root / "native-authorization.json"),
        "launcher_sha256": receipts.digest(LAUNCHER),
        "runs": runs,
        "disposition": disposition,
        "reason": reason,
        "owner": "MEASURE implementation lead",
        "next_condition": MISSING.get(reason),
    }


def client_version(executable: str | None = None) -> str | None:
    executable = executable or shutil.which("claude")
    if executable is None:
        return None
    with tempfile.TemporaryDirectory(prefix="mcp-client-version-") as directory:
        try:
            result = subprocess.run(
                [str(Path(executable).resolve()), "--version"],
                cwd=directory,
                env={"HOME": directory, "PATH": os.defpath, "CLAUDE_CONFIG_DIR": directory},
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=True,
                text=True,
            )
        except OSError, subprocess.SubprocessError:
            return None
    return parse_version(result.stdout)


def parse_version(output: str) -> str | None:
    match = re.fullmatch(r"([0-9]{1,4}(?:\.[0-9]{1,4}){2}) \(Claude Code\)\n?", output)
    return match[1] if match else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["measure"], required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--offline", action="store_true", help="Record open without invoking a client"
    )
    mode.add_argument(
        "--native-approval-sha256",
        help="Exact separately approved native-authorization.json digest",
    )
    args = parser.parse_args()
    try:
        manifest = receipts.preflight(args.manifest, args.root, "MEASURE")
        receipts.read_measure_storage(args.root, manifest)
        destination = args.root / "client-progress.json"
        receipts.require(
            not destination.exists() and not destination.is_symlink(), "stale_destination"
        )
        started = args.root / "native-started.json"
        receipts.require(not started.exists() and not started.is_symlink(), "native_already_started")
        collection_mode = "offline_no_version_probe" if args.offline else "local_version_probe"
        if args.native_approval_sha256 is not None:
            approval = receipts.private(args.root / "native-authorization.json")
            receipts.require(
                receipts.is_digest(args.native_approval_sha256)
                and receipts.digest(approval) == args.native_approval_sha256,
                "native_approval_digest",
            )
            auth = authorization(args.root, manifest)
            receipts.require(
                auth is not None
                and auth["model_authority"] == "approved_subscription_fixture_only",
                "native_authority",
            )
            collection_mode = "native"
        receipts.publish(
            args.root / receipts.CLIENT_MODE,
            receipts.client_mode_claim(args.root, manifest, collection_mode),
        )
        if args.native_approval_sha256 is not None:
            receipts.require(client_version(auth["client"]) == auth["version"], "native_version")
            receipts.publish(
                started,
                {
                    "binding": receipts.binding(manifest),
                    "authorization_sha256": args.native_approval_sha256,
                    "storage_sha256": receipts.digest(args.root / "july-storage.json"),
                    "started_ns": time.time_ns(),
                },
            )
            value = collect_native(args.root, manifest, auth)
            receipts.publish(destination, value)
            print(f"MEASURE client disposition {value['disposition']}")
            return 0
        version = None if args.offline else client_version()
        value = {
            "schema": "mcp_protocol_client_progress.v1",
            "binding": receipts.binding(manifest),
            "storage_sha256": receipts.digest(args.root / "july-storage.json"),
            "collected_ns": time.time_ns(),
            "client": manifest["measure"]["client"],
            "version": version,
            "reference": manifest["measure"]["reference"],
            "operation": manifest["measure"]["operation"],
            "evidence_kind": collection_mode,
            "authority": manifest["measure"]["authority"],
            "observed_spend_usd": {"client": 0, "indexer": 0},
            "disposition": "open",
            "reason": (
                "client_version_probe_skipped" if args.offline else
                ("native_invocation_not_authorized" if version else "client_version_unavailable")
            ),
            "owner": "MEASURE implementation lead",
            "next_condition": "authorized_fixture_july_call_with_native_observers",
        }
        receipts.publish(destination, value)
    except receipts.ReceiptError, OSError, ValueError, TypeError, KeyError:
        print("MEASURE client collection rejected", file=sys.stderr)
        return 1
    print("MEASURE client disposition open")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
