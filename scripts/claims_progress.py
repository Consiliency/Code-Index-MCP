"""Original-kind delivered PROGRESS intake for a measured adoption."""

from __future__ import annotations

import hashlib
from pathlib import Path

if __package__:
    from . import claims_evidence as evidence
    from . import collect_mcp_client_progress as collector
    from . import protocol_receipts as r
else:
    import claims_evidence as evidence
    import collect_mcp_client_progress as collector
    import protocol_receipts as r

FILES = evidence.RUNNER_FILES | {
    "run.json",
    "native-authorization.json",
    "client-progress-delivered.json",
    "native.json",
    "backend.json",
    "races.json",
}


def workload_sha256() -> str:
    """Match the workload without transferring the adapter's wheel/launcher identity."""
    return r.projection_digest(
        {
            "reference": "Consiliency/Code-Index-MCP",
            "revision": collector.REFERENCE_REVISION,
            "operation": "whole_repository_reindex",
            "profile": "lexical_only",
            "branch": "main",
            "initial_generation": None,
        }
    )


# Normalized event names preserve receive/send order through drain. A callback
# is a worker observation, never evidence of a sent notification.
SCHEDULES = {
    "cancel_first": [
        "send",
        "queue",
        "cancel_received",
        "writer_boundary",
        "queue",
        "unrelated_send",
        "worker_exit",
        "unrelated_reply",
        "drain",
    ],
    "completion_first": [
        "send",
        "reply",
        "cancel_received",
        "new_request",
        "late_callback",
        "unrelated_reply",
        "drain",
    ],
    "failed": ["send", "error", "late_callback", "drain"],
    "backpressure": ["blocked", "queue", "coalesced", "send", "send", "reply", "drain"],
    "no_token": ["writer_boundary", "reply", "drain"],
}


def verify_race(node: str, value: dict) -> None:
    """Check an ordered, request-correlated capture from the emitting product."""
    r.keys(
        value,
        {
            "schedule",
            "node",
            "tool",
            "request",
            "token",
            "events",
            "observation_id",
            "binding",
            "evidence_kind",
        },
        "claims_progress_trace",
    )
    schedule = value["schedule"]
    request, token = value["request"], value["token"]
    r.require(
        value["node"] == node
        and value["evidence_kind"] == "installed_product_wire"
        and schedule in SCHEDULES
        and r.is_digest(value["observation_id"])
        and type(request) is int
        and request > 0
        and value["tool"] in {"reindex", "write_summaries"}
        and (
            token is None
            if schedule == "no_token"
            else (type(token) is int and token == 0) or token == "active"
        ),
        "claims_progress_trace",
    )
    events = value["events"]
    r.require(
        type(events) is list and [event["kind"] for event in events] == SCHEDULES[schedule],
        "claims_progress_order",
    )
    last, last_send, progress = -1, -1000, -1
    for event in events:
        r.keys(event, {"kind", "ms", "request", "token", "progress"}, "claims_progress_frame")
        other = event["kind"].startswith("unrelated_") or event["kind"] == "new_request"
        expected_token = "other" if other else token
        ms = event["ms"]
        r.require(
            type(ms) is int
            and ms >= 0
            and ms >= last
            and type(event["request"]) is int
            and event["request"] == request + int(other)
            and type(event["token"]) is type(expected_token)
            and event["token"] == expected_token,
            "claims_progress_correlation",
        )
        last = ms
        if event["kind"] in {"send", "unrelated_send"}:
            count = event["progress"]
            r.require(type(count) is int and count >= 0, "claims_progress_value")
            if not other:
                r.require(count > progress and ms - last_send >= 1000, "claims_progress_rate")
                progress, last_send = count, ms
        else:
            r.require(event["progress"] is None, "claims_progress_late_frame")
    r.require(
        value["observation_id"]
        == r.projection_digest({k: v for k, v in value.items() if k != "observation_id"}),
        "claims_progress_identity",
    )


def races(observations: dict, expected: dict, binding: dict) -> None:
    """Verify coverage and identities independently for original and integrated traces."""
    r.keys(observations, set(expected), "claims_progress_inventory")
    seen = set()
    for node, value in observations.items():
        verify_race(node, value)
        r.require(
            value["binding"] == binding
            and [value["tool"], value["schedule"]] == expected[node]
            and value["observation_id"] not in seen,
            "claims_progress_binding",
        )
        seen.add(value["observation_id"])
    r.require(
        {tuple(pair) for pair in expected.values()}
        >= {(tool, schedule) for tool in ("reindex", "write_summaries") for schedule in SCHEDULES}
        and any(
            row["token"] == 0 and row["schedule"] == "completion_first"
            for row in observations.values()
        )
        and any(row["token"] == "active" for row in observations.values()),
        "claims_progress_coverage",
    )


def verify_delivery(
    base: Path,
    candidate: dict,
    measured: dict,
    client: dict,
    contract: dict,
    nodes: list[str],
) -> dict:
    """Require measured benefit again on the same pair with the installed launcher."""
    r.keys(
        contract,
        {"selector_sha256", "verifier_sha256", "argv_sha256", "cases"},
        "claims_progress_contract",
    )
    source = candidate["source_revision"]
    for key, filename in (
        ("selector_sha256", r.CLAIMS_PROGRESS[0]),
        ("verifier_sha256", "scripts/protocol_receipts.py"),
    ):
        r.require(
            hashlib.sha256(r.claims_git("show", f"{source}:{filename}")).hexdigest()
            == contract[key],
            "claims_progress_source",
        )
    r.require(
        sorted(contract["cases"]) == nodes
        and contract["argv_sha256"] == r.projection_digest(r.PYTEST_OPTIONS + r.CLAIMS_PROGRESS),
        "claims_progress_selector",
    )
    run = r.load(base / "run.json")
    r.keys(
        run,
        {
            "schema",
            "binding",
            "measurement_sha256",
            "scope",
            "contract",
            "authorization_sha256",
            "native_identity",
            "launcher_sha256",
        },
        "claims_progress_run",
    )
    binding = run["binding"]
    launcher = r.load(Path(candidate["install_root"]) / "install.json")["entrypoint_sha256"]
    r.require(
        run["schema"] == "mcp_product_progress.v1"
        and run["contract"] == contract
        and run["scope"] == measured["scope"]
        and run["measurement_sha256"] == measured["receipt_sha256"]
        and run["native_identity"] == measured["native_identity"]
        and run["launcher_sha256"] == launcher != client["launcher_sha256"]
        and r.is_digest(binding["nonce"], 32)
        and binding["nonce"] not in (candidate["nonce"], measured["binding"]["nonce"])
        and binding == {**r.binding(candidate), "phase": "PROGRESS", "nonce": binding["nonce"]},
        "claims_progress_identity",
    )
    # This grant is a separately reviewed input in the PROGRESS file set.
    # The measurement adapter's approval cannot authorize a product call.
    grant_path = base / "native-authorization.json"
    grant = r.load(grant_path)
    issued = grant.get("issued_ns")
    r.require(
        r.digest(grant_path) == run["authorization_sha256"] != client["authorization_sha256"]
        and r.is_digest(grant.get("approval"))
        and grant["approval"] != measured["approval"]
        and type(issued) is int
        and issued >= measured["completed_ns"]
        and grant
        == {
            "schema": "mcp_progress_native_authorization.v1",
            "approval": grant["approval"],
            "issued_ns": issued,
            "binding": binding,
            "native_identity": measured["native_identity"],
            "measurement_sha256": measured["receipt_sha256"],
            "launcher_sha256": launcher,
            "workload_sha256": workload_sha256(),
            "model_authority": "approved_subscription_fixture_only",
            "client_usd": 0,
            "indexer_usd": 0,
        }
        and all(type(grant[k]) is int for k in ("client_usd", "indexer_usd")),
        "claims_progress_authority",
    )
    receipt = r.load(base / "client-progress-delivered.json")
    r.keys(
        receipt,
        {
            "schema",
            "manifest_sha256",
            "native_sha256",
            "backend_sha256",
            "races_sha256",
            "collected_ns",
        },
        "claims_delivery",
    )
    r.require(
        receipt["schema"] == "mcp_delivered_client.v1"
        and all(
            receipt[f"{key}_sha256"] == r.digest(base / name)
            for key, name in (
                ("manifest", "run.json"),
                ("native", "native.json"),
                ("backend", "backend.json"),
                ("races", "races.json"),
            )
        ),
        "claims_delivery_bodies",
    )
    start, end = evidence.runner(base, "PROGRESS")
    r.require(
        type(receipt["collected_ns"]) is int and issued < receipt["collected_ns"] <= start < end,
        "claims_delivery_chronology",
    )
    report = r.load(base / "races.json")
    r.keys(report, {"manifest_sha256", "argv_sha256", "cases", "observations"}, "claims_races")
    r.require(
        report["manifest_sha256"] == receipt["manifest_sha256"]
        and report["argv_sha256"] == contract["argv_sha256"]
        and report["cases"] == dict.fromkeys(nodes, ["passed"] * 3),
        "claims_races",
    )
    races(report["observations"], contract["cases"], binding)
    backend = r.load(base / "backend.json")
    r.keys(
        backend,
        {
            "arm_id",
            "launcher_sha256",
            "adapter",
            "protocol",
            "entrypoint",
            "work",
            "updates",
            "workload_sha256",
            "result",
            "binding",
        },
        "claims_delivery_backend",
    )
    native = collector.native_observation(base / "native.json")
    work = backend["work"]
    collector.verify_backend_work(work, "delivered")
    delivered = {"arm_id": backend["arm_id"], "native": native, "work": work, "july_status": True}
    collector.verify_call_binding(delivered, "delivered")
    baseline = client["runs"]["baseline"]
    r.require(
        backend["adapter"] is False
        and backend["entrypoint"] == "index-it-mcp stdio"
        and backend["launcher_sha256"] == launcher
        and backend["protocol"] == r.JULY
        and backend["binding"] == binding
        and backend["workload_sha256"] == workload_sha256()
        and backend["result"] == "synchronous_complete"
        and all(backend["arm_id"] != arm["arm_id"] for arm in client["runs"].values())
        and all(
            native[key] == baseline["native"][key]
            for key in (
                "default_timeout_ms",
                "effective_timeout_ms",
                "version",
                "deadline_mode",
            )
        )
        and work["token_type"] is not None
        and work["synthetic_updates"] == 0
        and all(
            work["call_sha256"] != arm["work"]["call_sha256"]
            for arm in client["runs"].values()
            if arm["work"] is not None
        )
        and all(
            work[key] == baseline["work"][key]
            for key in ("token_type", "staged_files", "fresh_rows")
        )
        and native["token_path"] == "available"
        and native["outcome"] == "completed"
        and 0 < native["elapsed_ms"] <= 1_200_000
        and collector.consistent_completion(delivered)
        and collector.settled(delivered),
        "claims_delivery_pair",
    )
    updates = backend["updates"]
    r.require(
        issued + native["elapsed_ms"] * 1_000_000 <= receipt["collected_ns"],
        "claims_delivery_chronology",
    )
    r.require(
        type(updates) is list and 0 < len(updates) <= work["staged_files"],
        "claims_delivery_updates",
    )
    last_ms, last_value = -1000, -1
    for update in updates:
        r.keys(update, {"ms", "value", "call_sha256"}, "claims_delivery_update")
        ms, value = update["ms"], update["value"]
        r.require(
            type(ms) is int
            and type(value) is int
            and last_value < value
            and last_ms + 1000 <= ms <= native["elapsed_ms"]
            and update["call_sha256"] == native["call_sha256"],
            "claims_delivery_update",
        )
        last_ms, last_value = ms, value
    benefit = measured["scope"]["reason"]
    if benefit == "native_deadline_mitigation":
        # A late notification cannot retroactively reset an expired deadline.
        timeout = native["effective_timeout_ms"]
        previous = 0
        for update in updates:
            r.require(update["ms"] - previous < timeout, "claims_progress_deadline")
            previous = update["ms"]
        r.require(native["elapsed_ms"] - previous < timeout, "claims_progress_deadline")
    r.require(
        (benefit == "native_visible_advance" and native["visible"] == "advance")
        or (
            benefit == "native_deadline_mitigation"
            and native["reset"] == "observed"
            and native["elapsed_ms"] >= native["effective_timeout_ms"]
        ),
        "claims_delivered_benefit",
    )
    return {
        "binding": binding,
        "receipt_sha256": r.digest(base / "client-progress-delivered.json"),
        "benefit": benefit,
        "updates": len(updates),
        "completed_ns": end,
        "collected_ns": receipt["collected_ns"],
        "contract": contract,
    }
