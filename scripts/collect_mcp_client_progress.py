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
TIMED_OBSERVER = "mcp_measure_native_observer.v3"
TOKEN_FIELDS = {"token_type", "token_zero", "token_sha256"}
CORRELATION = TOKEN_FIELDS | {"call_sha256"}
MS = 1_000_000
SECOND = 1_000 * MS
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
    """Retain the historical observer schema alongside the timed native projection."""
    timed = type(value) is dict and value.get("schema") == TIMED_OBSERVER
    extra = TOKEN_FIELDS | {"started_ns", "events"} if timed else set()
    if timed and "capture" in value:
        # The collector adds this after the observer and fixture have drained.
        extra.add("capture")
        receipts.keys(value["capture"], {"setup_started_ns", "drained_ns"}, "native_capture")
        receipts.require(
            all(type(t) is int and t > 0 for t in value["capture"].values()), "native_capture"
        )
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
        }
        | extra,
    )
    receipts.require(
        value["schema"] in ("mcp_measure_native_observer.v2", TIMED_OBSERVER)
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
    if timed:
        verify_token(value)
        receipts.require(
            type(value["started_ns"]) is int
            and value["started_ns"] > 0
            and type(value["events"]) is list,
            "native_timing",
        )
        for event in value["events"]:
            receipts.keys(
                event,
                CORRELATION | {"kind", "value", "observed_ns", "deadline_ns"},
                "native_progress_event",
            )
            verify_token(event)
            receipts.require(
                receipts.is_digest(event["call_sha256"])
                and event["kind"] in ("advance", "reset")
                and type(event["value"]) is int
                and type(event["observed_ns"]) is int
                and (event["deadline_ns"] is None or type(event["deadline_ns"]) is int),
                "native_progress_event",
            )
    return value


def verify_token(value: dict) -> None:
    """Distinguish no token, integer zero and string tokens in every projection."""
    kind = value["token_type"]
    receipts.require(
        kind in (None, "int", "str")
        and type(value["token_zero"]) is bool
        and (not value["token_zero"] or kind == "int")
        and (
            value["token_sha256"] is None
            if kind is None
            else receipts.is_digest(value["token_sha256"])
            and value["token_sha256"] != value["call_sha256"]
        ),
        "native_token",
    )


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
        value["schema"] == "mcp_measurement_backend.v4"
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
        receipts.require("updates" in work, "native_updates")
    return value


def verify_backend_work(work: dict, arm: str) -> None:
    extra = set()
    if type(work) is dict and ("token_sha256" in work or "updates" in work):
        extra = {"token_sha256"} if arm == "delivered" else {"token_sha256", "updates"}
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
        }
        | extra,
    )
    if extra:
        verify_token(work)
        if arm != "delivered":
            receipts.require(
                type(work["updates"]) is list and len(work["updates"]) == work["synthetic_updates"],
                "native_updates",
            )
            for update in work["updates"]:
                verify_send(update)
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


def verify_send(update: dict, *, delivered: bool = False) -> None:
    """Allow only sanitized send metadata, including for incomplete runs."""
    fields = CORRELATION | {"value", "sent_ns"}
    if delivered:
        fields.add("ms")
    receipts.keys(update, fields, "claims_delivery_update")
    verify_token(update)
    receipts.require(
        receipts.is_digest(update["call_sha256"])
        and type(update["sent_ns"]) is int
        and type(update["value"]) is int
        and (not delivered or type(update["ms"]) is int),
        "claims_delivery_update",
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
    if native["schema"] == TIMED_OBSERVER:
        receipts.require(
            (
                native["token_type"] is None
                if work is None
                else all(key in work and native[key] == work[key] for key in TOKEN_FIELDS)
            ),
            "native_token_binding",
        )
    else:
        receipts.require(work is None or "token_sha256" not in work, "native_token_binding")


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


def verify_progress(run: dict, delivered_updates: list | None = None) -> None:
    """Replay independent native observations against actual, typed wire sends."""
    native, work = run["native"], run["work"]
    receipts.require(
        native.get("schema") == TIMED_OBSERVER
        and native["outcome"] in ("completed", "timeout")
        and (work is None or settled(run))
        and native["elapsed_ms"]
        and native["effective_timeout_ms"],
        "claims_native_timing",
    )
    start = native["started_ns"]
    end = start + native["elapsed_ms"] * MS
    timeout = native["effective_timeout_ms"] * MS
    deadline = start + timeout
    updates = (
        delivered_updates if delivered_updates is not None else (work["updates"] if work else [])
    )
    receipts.require(
        type(updates) is list
        and len(updates) <= (work["staged_files"] if work else 0)
        and (not updates or native["token_type"] is not None),
        "native_updates",
    )
    sends = {}
    previous, last_value = start - SECOND, 0
    for update in updates:
        verify_send(update, delivered=delivered_updates is not None)
        sent, value = update["sent_ns"], update["value"]
        receipts.require(
            all(update[key] == native[key] for key in CORRELATION)
            and previous + SECOND <= sent <= end
            and work["writer_started_ns"] <= sent <= work["writer_settled_ns"]
            and last_value < value <= work["staged_files"]
            and (delivered_updates is None or update["ms"] == (sent - start) // MS),
            "claims_delivery_update",
        )
        sends[value] = sent
        previous, last_value = sent, value

    # A send alone never extends a deadline. Only a timely observed native
    # reset for that specific send may do so, at most once per value.
    previous = start
    seen = {"advance": 0, "reset": 0}
    for event in native["events"]:
        kind, value, observed = event["kind"], event["value"], event["observed_ns"]
        receipts.require(
            all(event[key] == native[key] for key in CORRELATION)
            and kind in ("advance", "reset")
            and type(value) is int
            and value in sends
            and value > seen[kind]
            and type(observed) is int
            and max(previous, sends[value]) <= observed <= end,
            "native_progress_event",
        )
        receipts.require(observed < deadline, "claims_progress_deadline")
        if kind == "reset":
            deadline = observed + timeout
            receipts.require(
                type(event["deadline_ns"]) is int and event["deadline_ns"] == deadline,
                "claims_progress_deadline",
            )
        else:
            receipts.require(event["deadline_ns"] is None, "native_progress_event")
        previous, seen[kind] = observed, value
    receipts.require(
        bool(seen["advance"]) == (native["visible"] == "advance")
        and bool(seen["reset"]) == (native["reset"] == "observed"),
        "native_progress_summary",
    )
    if work and native["outcome"] == "completed":
        end = max(end, work["writer_settled_ns"])
    receipts.require(
        (not sends or max(sends.values()) < deadline)
        and (end < deadline if native["outcome"] == "completed" else end >= deadline),
        "claims_progress_deadline",
    )


def capture_usage(runs: dict, elapsed_ns: int, previous: dict | None = None) -> dict:
    """Charge only active captures to the shared D4 allowance, in nanoseconds."""
    usage = (
        dict(previous)
        if previous is not None
        else {
            "setup_ns": 0,
            "feasibility_ns": 0,
            "full_ns": 0,
            "full_arms": 0,
            "drain_ns": 0,
        }
    )
    # Wall time outside the observed calls and cleanup includes provisioning,
    # version checks and inter-arm setup. Never discount gaps within a capture.
    setup = elapsed_ns
    first = None
    drained = 0
    for label in ("feasibility", "baseline", "probe", "delivered"):
        if label not in runs:
            continue
        run = runs[label]
        native, work = run["native"], run["work"]
        capture = native.get("capture")
        receipts.keys(capture, {"setup_started_ns", "drained_ns"}, "native_capture")
        begin, finish = capture["setup_started_ns"], capture["drained_ns"]
        start = native["started_ns"]
        receipts.require(
            type(begin) is int
            and type(finish) is int
            and 0 < begin <= start
            and drained <= begin
            and type(native["elapsed_ms"]) is int,
            "claims_native_chronology",
        )
        if first is None:
            first = begin
        end = start + native["elapsed_ms"] * MS
        if work:
            receipts.require(
                start <= work["writer_started_ns"] <= end
                and (native["outcome"] != "completed" or work["writer_settled_ns"] <= end + MS),
                "claims_native_chronology",
            )
            end = max(end, work["writer_settled_ns"])
        receipts.require(end <= finish, "claims_native_chronology")
        duration = end - start
        cheap = label == "feasibility"
        receipts.require(0 < duration <= (300 if cheap else 1200) * SECOND, "claims_native_budget")
        usage["feasibility_ns" if cheap else "full_ns"] += duration
        usage["full_arms"] += int(not cheap)
        usage["drain_ns"] += finish - end
        setup -= finish - start
        drained = finish
    receipts.require(
        first is not None and drained - first <= elapsed_ns and setup >= 0,
        "claims_native_chronology",
    )
    usage["setup_ns"] += setup
    receipts.require(
        usage["setup_ns"] <= 900 * SECOND
        and usage["feasibility_ns"] <= 300 * SECOND
        and usage["full_arms"] <= 4
        and usage["drain_ns"] <= 1200 * SECOND
        and sum(v for k, v in usage.items() if k.endswith("_ns")) <= 7200 * SECOND,
        "claims_native_budget",
    )
    return usage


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
    if probe and probe["native"].get("schema") != native.get("schema"):
        return "open", "comparison_inconclusive"
    try:
        for label, run in (("baseline", baseline), ("probe", probe)):
            if run is not None:
                observed = run["native"]
                if observed.get("schema") == TIMED_OBSERVER:
                    verify_native_observation(observed)
                    if run["work"] is not None:
                        verify_backend_work(run["work"], run["arm"])
                    verify_call_binding(run, label)
                    verify_progress(run)
                elif (
                    observed["outcome"] == "completed" and (observed["elapsed_ms"] or 0) >= deadline
                ):
                    # A legacy update count cannot establish a deadline extension.
                    return "open", "comparison_inconclusive"
    except receipts.ReceiptError:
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
    setup_started = time.monotonic_ns()
    home = Path(tempfile.mkdtemp(prefix=f"{label}-", dir=root))
    retained = False
    try:
        run = observe_arm(home, manifest, auth, label, arm)
    except ObserverDrainError:
        retained = True
        raise
    finally:
        if not retained:
            shutil.rmtree(home)
    run["native"]["capture"] = {
        "setup_started_ns": setup_started,
        "drained_ns": time.monotonic_ns(),
    }
    return run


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
            "observer_schema": TIMED_OBSERVER,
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
    receipts.require(
        native["schema"] == TIMED_OBSERVER and "capture" not in native, "native_capture"
    )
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
    if (label == "feasibility" and feasibility_blocker(run) is None) or settled(run):
        verify_progress(run)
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
    if run.get("legacy") or not run["july_discovery"] or not run["july_status"]:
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
    started = root / "native-started.json"
    origin = receipts.load(started)["started_ns"] if started.exists() else time.time_ns()

    def collect(label: str, arm: str) -> dict:
        run = run_arm(root, manifest, auth, label, arm)
        ready = feasibility_blocker(run) is None if label == "feasibility" else settled(run)
        if ready and run["native"].get("schema") == TIMED_OBSERVER:
            capture_usage({**runs, label: run}, time.time_ns() - origin)
        runs[label] = run
        return run

    try:
        cheap = collect("feasibility", "suppressed")
        blocker = feasibility_blocker(cheap)
        if blocker is not None:
            reason = blocker
        else:
            baseline = collect("baseline", "suppressed")
            probe = None
            if probe_required(baseline):
                token = baseline["work"]["token_type"]
                arm = "emitting" if token is not None else "suppressed"
                probe = collect("probe", arm)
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
            receipts.publish(
                started,
                {
                    "binding": receipts.binding(manifest),
                    "authorization_sha256": args.native_approval_sha256,
                    "storage_sha256": receipts.digest(args.root / "july-storage.json"),
                    "started_ns": time.time_ns(),
                },
            )
            receipts.require(client_version(auth["client"]) == auth["version"], "native_version")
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
