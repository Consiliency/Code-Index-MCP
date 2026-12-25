"""Synthetic inputs for the offline join. Never imported by the driver or verifier."""

from __future__ import annotations

import hashlib
import io
import os
import platform
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from pytest import MonkeyPatch

from scripts import claims_evidence as evidence
from scripts import claims_progress as progress
from scripts import claims_successor as successor
from scripts import collect_mcp_client_progress as collector
from scripts import protocol_receipts as r
from scripts import validate_mcp_measure_note as notes

CHECKOUT = Path(__file__).resolve().parents[1]
REVIEW = "d" * 40
PUBLICATION = "c" * 40
LAUNCHER = "e" * 64
MEASURED = "4431d728c043ed31bb1ac66743c53df98cd090ef"
FIXTURE = "f" * 64
SYNTHETIC = {"fixture_only": True}
PACKAGED = "tests/test_mcp_sync_cancellation.py::test_july_cancel_session"
STORAGE_CASES = {
    PACKAGED: {
        "kind": "retained_entrypoint",
        "protocol": r.JULY,
        "summary_reachability": "provider_unavailable",
        "exit_status": 0,
        "injections": [],
    }
}
PROTOCOLS = ("2024-11-05", "2025-03-26", r.PMCP_PROTOCOL, r.JULY)
RUNTIME = {
    "versions": {"index-it-mcp": r.development_version(), "mcp": "2.3.0", "mcp-types": "2.3.0"},
    "python": [3, 14, 10],
}


def matrix_rows() -> list[dict]:
    """Use recognizable lexical outcomes, leaving unrelated parity cases opaque."""
    outcomes = {
        "tools.search_code.sync.ready": False,
        "tools.handshake.sync.refused": True,
        "tools.unknown_name.sync.unknown": -32602,
        "tools.unknown_method.sync.unknown": -32601,
    }
    rows = [
        {
            "protocol": protocol,
            "fixture": "installed_lexical",
            "evidence_kind": "packaged_stdio",
            "case_id": name,
            "is_error": value if type(value) is bool else None,
            **({"rpc_error_code": value} if type(value) is int else {}),
        }
        for protocol in PROTOCOLS
        for name, value in outcomes.items()
    ]
    return rows + [
        {"protocol": r.JULY, "fixture": "unrelated", "case_id": f"synthetic.{i}"}
        for i in range(373 - len(rows))
    ]


def wire_observations() -> dict:
    """Exercise the production source observation checks without launching clients."""
    observations = dict.fromkeys(r.TESTS["development_wire"].values())
    observations[r.TESTS["development_wire"]["development_child_identity"]] = {
        **RUNTIME,
        **r.CAPS,
        "origin": "development_checkout",
        "diagnostic_observed": True,
    }
    for case, node in r.TESTS["synthetic_peer"].items():
        observations[node] = (
            {"methods": ["server/discover"] * 2, "offers": ["2099-01-01", r.JULY]}
            if case == "retry_version_error"
            else {
                "methods": ["server/discover", "initialize", "notifications/initialized"],
                "offers": [r.JULY],
            }
        )
    for era in r.LEGACY:
        observations[r.TESTS["development_wire"][f"legacy_{era}"]] = {
            "offered": era,
            "negotiated": era,
            "transport": "locked_sdk_stdio",
            "handler": "injected_call_tool",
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
                        for path, keys in r.legacy_frame_schema(index).items()
                    },
                    "envelope": "tool_result" if index in {3, 8} else "rpc_result",
                    "text_sha256": r.projection_digest(r.LEGACY_TEXT) if index in {3, 8} else None,
                }
                for index, method in enumerate(r.LEGACY_METHODS, 1)
            ],
        }
    return observations


def folder(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def replace(path: Path, value: dict) -> None:
    path.unlink(missing_ok=True)
    r.publish(path, value)


def stamp(
    base: Path, phase: str, started_ns: int, log: str = "synthetic", *, finished_ns=None
) -> None:
    def instant(ns: int) -> str:
        seconds, remainder = divmod(ns, 10**9)
        return (
            datetime.fromtimestamp(seconds, timezone.utc)
            .replace(microsecond=remainder // 1000)
            .isoformat()
        )

    directory = folder(base / "verification")
    output = directory / "verification.log"
    fields = {}
    manifest_path = base / ("run.json" if phase == "PROGRESS" else "evidence/run.json")
    if phase != "CLAIMS" and manifest_path.exists():
        original = r.load(manifest_path)
        nonce = (original["binding"] if phase == "PROGRESS" else original)["nonce"]
        digest = r.digest(manifest_path)
        log += f"\nmcp-phase-run {phase} {nonce} {digest}"
        fields = {"nonce": nonce, "manifest_sha256": digest}
    output.write_text(log + "\n")
    output.chmod(0o600)
    r.publish(
        directory / "verification.json",
        {
            "suite": {
                "argv": ["bash", "scripts/check_mcp_protocol_phase.sh", phase],
                "exit_code": 0,
            },
            "started_at": instant(started_ns),
            "finished_at": instant(finished_ns or time.time_ns()),
            "log_sha256": r.digest(output),
            **fields,
        },
    )


def arm(label: str, token: bool) -> dict:
    arm_id = r.projection_digest(label)
    call = None if label == "cheap" else r.projection_digest([label])
    started = {"cheap": 1, "baseline": 4, "probe": 11, "delivered": 20}[label] * collector.SECOND
    issued = {
        "call_sha256": call,
        "token_type": "int" if token and call else None,
        "token_zero": bool(token and call),
        "token_sha256": r.projection_digest([label, "int", 0]) if token and call else None,
    }
    emitting = label in {"probe", "delivered"}
    sent = started + 200 * collector.MS
    return {
        "arm": "emitting" if label == "probe" else "suppressed",
        "arm_id": arm_id,
        "fixture": FIXTURE,
        "july_discovery": True,
        "july_status": True,
        "legacy": False,
        "client_projection": collector.CLIENT_PROJECTION,
        "native": {
            "schema": collector.TIMED_OBSERVER,
            "version": "1.2.3",
            "arm_id": arm_id,
            **issued,
            "started_ns": started,
            "capture": {
                "setup_started_ns": started - 250 * collector.MS,
                "drained_ns": started + (2000 if label == "cheap" else 6500) * collector.MS,
            },
            "events": (
                [
                    {
                        **issued,
                        "kind": "advance",
                        "observed_ns": sent + collector.MS,
                        "value": 1,
                        "deadline_ns": None,
                    }
                ]
                if emitting
                else []
            ),
            "call_ordinal": 1,
            "default_timeout_ms": 5000,
            "effective_timeout_ms": 5000,
            "deadline_mode": "normal",
            "elapsed_ms": 1450 if label == "delivered" else 1200,
            "outcome": "completed",
            "visible": "advance" if emitting else "none",
            "reset": "unchanged",
            "token_path": "available" if token else "unavailable",
            "client_usd": 0,
        },
        "work": (
            None
            if not call
            else {
                "ordinal": 1,
                **issued,
                "updates": [{**issued, "sent_ns": sent, "value": 1}] if emitting else [],
                "synthetic_updates": int(label == "probe"),
                "writer_success": True,
                "cancelled": False,
                "writer_started_ns": started + 10 * collector.MS,
                "writer_settled_ns": started
                + (1310 if label == "delivered" else 1110) * collector.MS,
                "stage_sha256": "a" * 64,
                "stage_published": True,
                "published_generation_sha256": "a" * 64,
                "fresh_generation_sha256": "a" * 64,
                "staged_files": 3,
                "fresh_rows": 3,
                "fresh_attributed_rows": 3,
            }
        ),
    }


def native(base: Path, candidate: dict, adopt: bool) -> tuple[dict, dict]:
    root = folder(base / "evidence")

    def original_digest(path: str) -> str:
        return hashlib.sha256(r.claims_git("show", f"{MEASURED}:{path}")).hexdigest()

    # Give each simulated operation an explicit time window, without sleeping.
    second = 10**9
    origin = time.time_ns() - 60 * second

    def created(path, offset):
        when = origin + offset * second
        os.utime(path, ns=(when, when))

    manifest = {
        **{k: v for k, v in candidate.items() if k not in {"candidate_tree", "fixture_only"}},
        "source_checkout": str(CHECKOUT),
        "schema": "mcp_protocol_run.v1",
        "phase": "MEASURE",
        "nonce": "2" * 32,
        "verifier_revision": MEASURED,
        "source_revision": MEASURED,
        "lock_sha256": original_digest("uv.lock"),
        "config_sha256": original_digest("scripts/check_mcp_protocol_phase.sh"),
        "fixture_sha256": original_digest("tests/test_mcp_sync_cancellation.py"),
        "scenarios": {"measure_storage": [PACKAGED]},
        "caps": r.CAPS,
        "authority": "disposable_local_fixture",
        "wheel_sha256": "d" * 64,
        "measure": {
            "client": "Claude Code",
            "reference": "Consiliency/Code-Index-MCP",
            "operation": "whole_repository_reindex",
            "accepted_wire": str(base / "synthetic-wire.json"),
            "authority": {"client_usd": 0, "indexer_usd": 0, "native_invocation": False},
        },
    }
    r.publish(
        base / "synthetic-wire.json",
        {"binding": r.binding(manifest), "schema": "mcp_protocol_wire.v1", **SYNTHETIC},
    )
    r.publish(root / "run.json", manifest)
    created(root / "run.json", -1)
    r.publish(root / "storage.started", {})
    created(root / "storage.started", 0)
    storage = {
        "schema": "mcp_protocol_july_storage.v2",
        "invocation": "original",
        "exit_status": 0,
        "cases": STORAGE_CASES,
        "binding": r.binding(manifest),
        "captured_ns": origin + second,
    }
    r.publish(root / "july-storage.json", storage)
    created(root / "july-storage.json", 1)
    r.publish(root / r.CLIENT_MODE, r.client_mode_claim(root, manifest, "native"))
    created(root / r.CLIENT_MODE, 2)
    executable = Path(sys.executable).resolve()
    observer = base / "observer"
    observer.write_text("#!/bin/sh\nexit 1\n")
    observer.chmod(0o700)
    auth = {
        "schema": "mcp_measure_native_authorization.v1",
        "approval": "a" * 64,
        "binding": r.binding(manifest),
        "version": "1.2.3",
        "launcher_sha256": r.digest(collector.LAUNCHER),
        "client_argv": [],
        "model_authority": "approved_subscription_fixture_only",
        "client_usd": 0,
        "indexer_usd": 0,
        "client": str(executable),
        "client_sha256": r.digest(executable),
        "observer": str(observer),
        "observer_sha256": r.digest(observer),
    }
    r.publish(root / "native-authorization.json", auth)
    created(root / "native-authorization.json", 1)
    binding = {
        "binding": r.binding(manifest),
        "authorization_sha256": r.digest(root / "native-authorization.json"),
        "storage_sha256": r.digest(root / "july-storage.json"),
    }
    r.publish(root / "native-started.json", {**binding, "started_ns": origin + 2 * second})
    created(root / "native-started.json", 2)
    runs = {"feasibility": arm("cheap", adopt), "baseline": arm("baseline", adopt)}
    if adopt:
        runs["probe"] = arm("probe", True)
    client = {
        **binding,
        **{key: manifest["measure"][key] for key in ("client", "operation", "reference")},
        "schema": "mcp_protocol_client_progress.v2",
        "version": auth["version"],
        "owner": "MEASURE implementation lead",
        "next_condition": None,
        "evidence_kind": "named_client_instrumented_backend",
        "runs": runs,
        "launcher_sha256": auth["launcher_sha256"],
        "collected_ns": origin + 30 * second,
        "disposition": "adopt" if adopt else "decline",
        "reason": collector.decision(runs["baseline"], runs.get("probe"))[1],
    }
    r.publish(root / "client-progress.json", client)
    created(root / "client-progress.json", 30)
    note = base / "note.md"
    with MonkeyPatch.context() as patch:
        patch.setattr(r, "MEASURE_CASES", {PACKAGED: r.MEASURE_CASES[PACKAGED]})
        patch.setattr(collector, "fixture_identity", lambda _: (FIXTURE, "a" * 64))
        note.write_text(notes.render(root, manifest) + "\n")
    note.chmod(0o600)
    created(note, 31)
    start = origin + 32 * second
    with MonkeyPatch.context() as patch:
        patch.setattr(r, "time", SimpleNamespace(time_ns=lambda: start + second))
        r.start_measure(root, manifest, note)
    created(root / "driver.started", 33)
    r.publish(
        root / "pytest-measure-storage.json",
        {
            **storage,
            "invocation": "replay",
            "captured_ns": origin + 34 * second,
        },
    )
    created(root / "pytest-measure-storage.json", 34)
    for offset, group in enumerate(r.MEASURE_CONTROL_GROUPS, start=35):
        r.publish(
            root / f"pytest-{group}.json",
            {
                "schema": "mcp_protocol_measure_controls.v1",
                "invocation": group,
                "exit_status": 0,
                "binding": r.binding(manifest),
                "cases": dict.fromkeys(
                    r.measure_control_nodes(group),
                    dict.fromkeys(["setup", "call", "teardown"], "passed"),
                ),
            },
        )
        created(root / f"pytest-{group}.json", offset)
    stamp(base, "MEASURE", start, finished_ns=origin + 37 * second)
    return manifest, client


def traces(contract: dict, binding: dict) -> dict:
    result = {}
    for node, (tool, schedule) in contract["cases"].items():
        token = None if schedule == "no_token" else "active" if tool == "write_summaries" else 0
        events = []
        for index, kind in enumerate(progress.SCHEDULES[schedule]):
            other = kind.startswith("unrelated_") or kind == "new_request"
            events.append(
                {
                    "kind": kind,
                    "ms": index * 1000,
                    "request": 9 + int(other),
                    "token": "other" if other else token,
                    "progress": index if kind in {"send", "unrelated_send"} else None,
                }
            )
        result[node] = {
            "binding": binding,
            "tool": tool,
            "node": node,
            "schedule": schedule,
            "events": events,
            "evidence_kind": "installed_product_wire",
            "request": 9,
            "token": token,
        }
        result[node]["observation_id"] = r.projection_digest(result[node])
    return result


def delivery(base: Path, candidate: dict, measured: dict, client: dict) -> dict:
    contract = {
        "selector_sha256": hashlib.sha256(b"synthetic selector").hexdigest(),
        "verifier_sha256": r.digest(CHECKOUT / "scripts/protocol_receipts.py"),
        "argv_sha256": r.projection_digest(r.PYTEST_OPTIONS + r.CLAIMS_PROGRESS),
        "cases": {
            f"{r.CLAIMS_PROGRESS[0]}::test_{tool}_{schedule}": [tool, schedule]
            for tool in ("reindex", "write_summaries")
            for schedule in progress.SCHEDULES
        },
    }
    binding = {**r.binding(candidate), "phase": "PROGRESS", "nonce": "3" * 32}
    auth = r.load(base.parent / "measure/evidence/native-authorization.json")
    run = {
        "schema": "mcp_product_progress.v1",
        "binding": binding,
        "contract": contract,
        "scope": r.claims_measured_scope(client, measured),
        "measurement_sha256": r.digest(base.parent / "measure/evidence/client-progress.json"),
        "launcher_sha256": LAUNCHER,
        "native_identity": {
            "client_sha256": auth["client_sha256"],
            "observer_sha256": auth["observer_sha256"],
            "argv_sha256": r.projection_digest(auth["client_argv"]),
        },
    }
    grant = {
        "schema": "mcp_progress_native_authorization.v1",
        "approval": "2" * 64,
        "issued_ns": time.time_ns() - 10 * 10**9,
        "binding": binding,
        "native_identity": run["native_identity"],
        "launcher_sha256": LAUNCHER,
        "measurement_sha256": run["measurement_sha256"],
        "workload_sha256": progress.workload_sha256(),
        "model_authority": "approved_subscription_fixture_only",
        "client_usd": 0,
        "indexer_usd": 0,
    }
    r.publish(base / "native-authorization.json", grant)
    run["authorization_sha256"] = r.digest(base / "native-authorization.json")
    r.publish(base / "run.json", run)
    delivered = arm("delivered", True)
    updates = delivered["work"].pop("updates")
    for update in updates:
        update["ms"] = (update["sent_ns"] - delivered["native"]["started_ns"]) // collector.MS
    r.publish(base / "native.json", delivered["native"])
    r.publish(
        base / "backend.json",
        {
            "arm_id": delivered["arm_id"],
            "launcher_sha256": LAUNCHER,
            "adapter": False,
            "protocol": r.JULY,
            "july_discovery": delivered["july_discovery"],
            "july_status": delivered["july_status"],
            "legacy": delivered["legacy"],
            "entrypoint": "index-it-mcp stdio",
            "work": delivered["work"],
            "workload_sha256": progress.workload_sha256(),
            "binding": binding,
            "result": "synchronous_complete",
            "updates": updates,
        },
    )
    r.publish(
        base / "races.json",
        {
            "manifest_sha256": r.digest(base / "run.json"),
            "argv_sha256": contract["argv_sha256"],
            "cases": dict.fromkeys(contract["cases"], ["passed"] * 3),
            "observations": traces(contract, binding),
        },
    )
    r.publish(
        base / "client-progress-delivered.json",
        {
            "schema": "mcp_delivered_client.v2",
            "started_ns": grant["issued_ns"] + collector.SECOND,
            "collected_ns": time.time_ns(),
            "manifest_sha256": r.digest(base / "run.json"),
            **{
                key + "_sha256": r.digest(base / f"{key}.json")
                for key in ("native", "backend", "races")
            },
        },
    )
    stamp(base, "PROGRESS", time.time_ns())
    return contract


def prepare(base: Path, adopt: bool) -> dict:
    base.chmod(0o700)
    folder(base / "integrated")
    replay = folder(base / "replay")
    install = folder(base / "install")
    r.publish(install / "install.json", {"entrypoint_sha256": LAUNCHER})
    common = {
        "phase": "CLAIMS",
        "verifier_revision": r.git_revision(CHECKOUT),
        "platform": [platform.system(), platform.machine()],
        "owner": os.getuid(),
        "lock_sha256": r.digest(CHECKOUT / "uv.lock"),
        "verifier_python": sys.executable,
    }
    candidate = {
        **common,
        **SYNTHETIC,
        "nonce": "1" * 32,
        "source_revision": common["verifier_revision"],
        "candidate_tree": r.claims_git("rev-parse", "HEAD^{tree}").decode().strip(),
        "fixture_sha256": FIXTURE,
        "config_sha256": "a" * 64,
        "install_root": str(install),
        "wheel_sha256": "b" * 64,
        "wheel": str(install / "fixture.whl"),
    }
    r.publish(replay / "run.json", candidate)
    historical = folder(base / "historical")
    for kind in r.CLAIMS_ORIGINALS:
        folder(historical / kind)
    folder(historical / "measure/evidence")
    r.publish(historical / "measure/evidence/run.json", SYNTHETIC)
    r.publish(historical / "measure/evidence/july-storage.json", {"cases": STORAGE_CASES})
    folder(historical / "tools/export")
    r.publish(historical / "tools_before", SYNTHETIC)
    r.publish(historical / "tools/export/pmcp-after-tools.json", SYNTHETIC)
    r.publish(
        historical / "tools/export/tool-outcomes.json",
        {"case_index": matrix_rows()},
    )
    nodes = {
        "claims-docs": sorted(r.CLAIMS_REQUIRED_DOC_NODES),
        "claims-docs-measure-original": list(r.CLAIMS_SELECTORS["claims-docs-measure-original"]),
        **{group: sorted(selectors) for group, selectors in r.CLAIMS_FINAL_SELECTORS.items()},
        "claims-wire": sorted(wire_observations()),
        "claims-task-races": sorted(
            {r._TASKS_DIRECTORY_PAIR}
            | {
                "tests/test_mcp_task_result_contract.py::"
                f"test_task_result_matches_revision_specific_ordinary_projection[{era}]"
                for era in r.LEGACY
            }
        ),
        "claims-legacy-storage": [r._TASKS_LOCKED_PAIR],
        "claims-tools": sorted(r.CLAIMS_TOOLS_NODES),
        "claims-measure-storage": [PACKAGED],
        "claims-measure-controls": sorted(r.measure_control_nodes("measure-controls")),
        "claims-controls": sorted(
            f"tests/test_mcp_protocol_receipts.py::{name}"
            for name in (
                "test_claims_reconcile_controls",
                "test_claims_installed_declaration_controls",
                "test_claims_matrix_wrong_group_and_missing_witness",
            )
        ),
    }
    slots = dict.fromkeys(successor.FILES)
    for kind in ("tools", "measure", "pmcp", "progress"):
        if kind != "progress" or adopt:
            slots[kind] = str(folder(base / kind))
    measured, client = native(base / "measure", candidate, adopt)
    contract = None
    if adopt:
        contract = delivery(base / "progress", candidate, measured, client)
        nodes["claims-progress"] = sorted(contract["cases"])
    files = {}
    for kind, location in slots.items():
        if location is None:
            continue
        files[kind] = {}
        for name in successor.FILES[kind]:
            path = Path(location) / name
            if not path.parent.exists():
                folder(path.parent)
            if not path.exists():
                r.publish(path, SYNTHETIC)
            files[kind][name] = r.digest(path)
    review = {
        "schema": "mcp_claims_review.v1",
        "candidate": {**r.binding(candidate), "candidate_tree": candidate["candidate_tree"]},
        "nodes_sha256": r.projection_digest(nodes),
        "files": files,
        "tools_decision": SYNTHETIC,
        "scope": r.claims_measured_scope(client, measured),
        "authorization_sha256": client["authorization_sha256"],
        "reconsider": None if adopt else successor.TRIGGER,
        "progress_contract": contract,
    }
    r.publish(base / "synthetic-review.json", review)
    manifest = {
        **common,
        "schema": "mcp_claims_run.v2",
        "mode": "final",
        "nonce": "4" * 32,
        "replay": {
            "manifest": str(replay / "run.json"),
            "manifest_sha256": r.digest(replay / "run.json"),
        },
        "nodes": nodes,
        "successor": {"review_revision": REVIEW, **slots},
        "originals": {
            key: str(historical / key)
            for key in (*r.CLAIMS_ORIGINALS, "tools_before", "measure_note")
        },
    }
    r.publish(base / "final.json", manifest)
    return manifest


def install_doubles(base: Path, patch: MonkeyPatch) -> None:
    """Replace unavailable operational dependencies only in this test process."""
    review = r.load(base / "synthetic-review.json")
    manifest = r.load(base / "final.json")
    real_git = r.claims_git
    original_contract = r.claims_observation_contract

    def git(*args: str) -> bytes:
        if args[0] == "diff":
            if args[3] in (REVIEW, PUBLICATION):
                return b""
            if args[2:4] == (MEASURED, MEASURED):
                return b""
            if args[2] == MEASURED:
                return b"changed" if review["scope"]["disposition"] == "adopt" else b""
            if args[2] == r.CLAIMS_LANDINGS["runtime"][0]:
                return b"changed"
        if args[0] == "show" and args[1].endswith(":" + r.CLAIMS_PROGRESS[0]):
            return b"synthetic selector"
        if args[0] == "show" and args[1].startswith(PUBLICATION + ":"):
            path = args[1].split(":", 1)[1]
            historical = real_git("show", f"HEAD:{path}")
            if path == r.CLAIMS_EVALUATION:
                return historical + (base / "synthetic-addendum.md").read_bytes()
            return historical
        if args[0] == "merge-base" and (
            args[-1] in (REVIEW, PUBLICATION) or args[-2] == PUBLICATION
        ):
            return b""
        if args == ("show", f"{manifest['verifier_revision']}:scripts/protocol_receipts.py"):
            return (CHECKOUT / "scripts/protocol_receipts.py").read_bytes()
        return real_git(*args)

    def record(revision: str, name: str) -> dict:
        if name.startswith("runs/"):
            return r.load(base / "synthetic-runner.json")
        assert name == "successor.json" and revision == REVIEW
        return review

    patch.setattr(r, "claims_git", git)
    patch.setattr(evidence, "git_json", record)
    patch.setattr(r, "verify_source", lambda *_: None)
    patch.setattr(r, "verify_checkout", lambda *_: None)
    patch.setattr(r, "verify_pytest_plugins", lambda *_: None)
    patch.setattr(r, "preflight_collections", lambda *_: None)
    patch.setattr(r, "claims_original", lambda kind, path: (Path(path), None))
    patch.setattr(
        r, "claims_wire", lambda _: {"binding": SYNTHETIC, "receipts": r.CLAIMS_ORIGINALS["wire"]}
    )
    patch.setattr(
        r,
        "claims_measure",
        lambda *_: {
            "binding": SYNTHETIC,
            "receipts": r.CLAIMS_ORIGINALS["measure"],
            "note_custody": "original_bytes_and_chronology_checked",
            "disposition": "open",
        },
    )
    patch.setattr(
        r,
        "claims_tools",
        lambda *_: ({"ordinary_pmcp": SYNTHETIC, "ordinary_pmcp_intake": "synthetic"}, []),
    )
    patch.setattr(r, "claims_tools_archive", lambda *_: SYNTHETIC)
    patch.setattr(r, "claims_earlier_installed_tools", lambda *_: SYNTHETIC)
    patch.setattr(evidence, "tools_custody", lambda *_: SYNTHETIC)
    patch.setattr(
        evidence,
        "pmcp_checkpoint",
        lambda _, candidate: {
            "binding": {**r.binding(candidate), "phase": "TASKS", "nonce": "5" * 32},
            "receipt_sha256": "6" * 64,
            "completed_ns": (base / "pmcp/evidence/run.json").stat().st_mtime_ns,
        },
    )
    patch.setattr(collector, "fixture_identity", lambda _: (FIXTURE, "a" * 64))
    patch.setattr(r, "MEASURE_CASES", {PACKAGED: r.MEASURE_CASES[PACKAGED]})
    patch.setattr(r, "ACCEPTED_WIRE_SHA256", r.digest(base / "measure/synthetic-wire.json"))
    read_storage = r.read_measure_storage
    patch.setattr(
        r,
        "read_measure_storage",
        lambda root, m, **kw: (
            {"cases": STORAGE_CASES} if m == SYNTHETIC else read_storage(root, m, **kw)
        ),
    )
    patch.setattr(evidence, "retained_install", lambda m: SYNTHETIC)
    patch.setattr(r, "wheel_version", lambda _: "1.6.0")
    patch.setattr(r, "TASKS_OBSERVATIONS", {})
    patch.setattr(
        r,
        "claims_observation_contract",
        lambda name, manifest=None: (
            original_contract(name, manifest)
            if name in {"claims-progress", "claims-measure-storage", "claims-wire"}
            else ("", {}, None)
        ),
    )
    patch.setattr(
        r,
        "verify_claims_installed_replay",
        lambda _: (base / "replay/run.json", r.load(base / "replay/run.json")),
    )
    patch.setattr(r, "verify_tools_matrix", lambda *_: matrix_rows())


def synthetic_replay(base: Path, manifest: dict) -> None:
    root = base / "integrated"
    path = base / "replay/wire.json"
    review = r.load(base / "synthetic-review.json")
    started = time.time_ns()
    r.publish(
        path,
        {
            **SYNTHETIC,
            "binding": review["candidate"],
            "started_ns": started,
            "elapsed_ns": 1,
            "probe": RUNTIME,
            "declarations": [
                {"case_id": name, "observation_id": r.projection_digest(name)}
                for name in r.CLAIMS_DECLARATIONS
            ],
        },
    )
    r.publish(
        root / "replay.status",
        {
            "binding": r.claims_replay_binding(base / "final.json", manifest),
            "exit_status": 0,
            "wire_sha256": r.digest(path),
        },
    )


def run_matrix_control(base: Path) -> None:
    """Exercise the required control against prior groups before recording its pass."""
    from tests.test_mcp_protocol_receipts import test_claims_matrix_wrong_group_and_missing_witness

    original = subprocess.run

    def guard(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        if argv[0] == "git":
            return original(argv, **kwargs)
        assert argv[0] == "timeout" and "scripts/release_smoke.py" in argv
        wire = base / "replay/wire.json"
        assert argv[-2:] == ["--wire-receipt", str(wire)]
        r.publish(base / "synthetic-reuse.json", {"wire_sha256": r.digest(wire)})
        return subprocess.CompletedProcess(
            argv, 1, stderr=b"CLAIMS failed (claims_replay_root_used)\n"
        )

    with tempfile.TemporaryDirectory() as scratch, MonkeyPatch.context() as patch:
        patch.setattr(subprocess, "run", guard)
        with redirect_stdout(io.StringIO()) as stream:
            capture = SimpleNamespace(readouterr=lambda: SimpleNamespace(out=stream.getvalue()))
            test_claims_matrix_wrong_group_and_missing_witness(Path(scratch), patch, capture)


def synthetic_group(base: Path, manifest: dict) -> None:
    root = base / "integrated"
    name = os.environ["MCP_PROTOCOL_PYTEST_INVOCATION"]
    assert tuple(sys.argv[3:]) == r.PYTEST_OPTIONS + r.claims_selectors("final", manifest)[name]
    if name == "claims-controls":
        run_matrix_control(base)
    report = {
        "schema": "mcp_claims_pytest.v1",
        "binding": r.claims_report_binding(base / "final.json", manifest, name),
        "cases": dict.fromkeys(manifest["nodes"][name], ["passed"] * 3),
        "exit_status": 0,
    }
    if name not in r.CLAIMS_SELECTORS:
        report["observations"] = {}
    if name == "claims-wire":
        report["observations"] = wire_observations()
    if name == "claims-measure-storage":
        report["observations"] = STORAGE_CASES
    if name == "claims-tools":
        candidate = r.load(base / "synthetic-review.json")["candidate"]
        lexical = {
            f"tools-installed-{protocol}.json": {
                "protocol": protocol,
                "source_revision": candidate["source_revision"],
                "wheel_sha256": candidate["wheel_sha256"],
                "sessions": {"ready": {"identity": RUNTIME}},
                "cases": {
                    row["case_id"]: SYNTHETIC
                    for row in matrix_rows()
                    if row["protocol"] == protocol and row["fixture"] == "installed_lexical"
                },
            }
            for protocol in PROTOCOLS
        }
        for file in r.CLAIMS_MATRIX_WITNESSES:
            r.publish(root / file, lexical.get(file, SYNTHETIC))
        report["witness_sha256"] = r.claims_matrix_witnesses(root)
    if name == "claims-progress":
        review = r.load(base / "synthetic-review.json")
        report["observations"] = traces(review["progress_contract"], review["candidate"])
    r.publish(root / f"pytest-{name}.json", report)


def invoke() -> int:
    """Run the actual CLI or supply a synthetic producer for the shell fixture."""
    if sys.argv[1] in ("-", "-c"):
        os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
    base = Path(sys.argv[0]).parent
    manifest = r.load(base / "final.json")
    with MonkeyPatch.context() as patch:
        install_doubles(base, patch)
        if sys.argv[1:3] == ["-m", "pytest"]:
            synthetic_group(base, manifest)
            return 0
        assert sys.argv[1] == "scripts/protocol_receipts.py"
        sys.argv.pop(0)
        if sys.argv[1] == "run-claims-replay":
            synthetic_replay(base, manifest)
            return 0
        return r.main()
