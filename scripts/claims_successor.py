"""Versioned, offline join of independent CLAIMS inputs and integrated reports."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from . import claims_evidence as evidence
    from . import claims_progress as progress
    from . import protocol_receipts as r
else:
    import claims_evidence as evidence
    import claims_progress as progress
    import protocol_receipts as r

TRIGGER = "repeat_on_client_version_deadline_or_workload_change"
FILES = {
    "tools": evidence.TOOLS_FILES,
    "measure": evidence.MEASURE_FILES,
    "pmcp": evidence.PMCP_FILES,
    "progress": progress.FILES,
}


def _gap(gaps: list, kind: str, reason: str) -> None:
    owner = {"tools": "TOOLS", "measure": "MEASURE", "progress": "PROGRESS"}.get(kind, "CLAIMS")
    gaps.append(
        {
            "input": kind,
            "reason": reason,
            "locator": f"successor/{kind}",
            "owner": f"{owner} implementation lead",
            "next_condition": "supply_reviewed_original_bodies_and_matching_runner",
        }
    )


def review_record(manifest: dict, candidate: dict) -> dict:
    """Take expected hashes and scope from landed history, never the supplied receipts."""
    revision = manifest["successor"]["review_revision"]
    review = evidence.git_json(revision, "successor.json")
    r.keys(
        review,
        {
            "schema",
            "candidate",
            "nodes_sha256",
            "files",
            "tools_decision",
            "scope",
            "reconsider",
            "authorization_sha256",
            "progress_contract",
        },
        "claims_review_fields",
    )
    source = manifest["verifier_revision"]
    r.claims_git("merge-base", "--is-ancestor", source, revision)
    r.require(
        not r.claims_git(
            "diff",
            "--name-only",
            source,
            revision,
            "--",
            *evidence.PRODUCT,
            "scripts",
            "tests",
            "specs",
        )
        and review["schema"] == "mcp_claims_review.v1"
        and candidate["source_revision"] == source
        and candidate["candidate_tree"]
        == r.claims_git("rev-parse", f"{source}^{{tree}}").decode().strip()
        and review["candidate"]
        == {**r.binding(candidate), "candidate_tree": candidate["candidate_tree"]}
        and review["nodes_sha256"] == r.projection_digest(manifest["nodes"]),
        "claims_review_candidate",
    )
    return review


def read_inputs(manifest: dict, originals: dict, applicability: dict, gaps: list) -> dict:
    """Admit the original kinds independently. Missing inputs stay attributable."""
    slots = manifest["successor"]
    required = {"tools", "measure"}
    if applicability["original_kind_replay_required"]:
        required.add("pmcp")
    if slots["review_revision"] is None or manifest["replay"] is None:
        _gap(gaps, "review", "claims_review_or_candidate_unavailable")
        for kind in sorted(required):
            _gap(gaps, kind, "claims_original_not_admitted")
        return {}
    candidate = r.load(Path(manifest["replay"]["manifest"]))
    review = review_record(manifest, candidate)
    disposition = review["scope"]["disposition"]
    if disposition == "adopt":
        required.add("progress")
    elif disposition == "open":
        _gap(gaps, "measure", "claims_native_decision_open")
        return {}
    else:
        r.require(disposition == "decline", "claims_disposition")
    r.keys(review["files"], required, "claims_required_inputs")
    result = {
        "review_revision": slots["review_revision"],
        "candidate": review["candidate"],
        "nodes_sha256": review["nodes_sha256"],
        "files": review["files"],
    }
    for kind in FILES.keys() - required:
        r.require(slots[kind] is None, "claims_unexpected_input")
    for kind in ("tools", "measure", "pmcp", "progress"):
        if kind not in required:
            continue
        if not slots[kind]:
            _gap(gaps, kind, "claims_original_missing")
            continue
        base = Path(slots[kind])
        try:
            evidence.bound_files(base, review["files"][kind], FILES[kind])
            if kind == "tools":
                if "archived_full_verifier" not in originals.get("tools", {}):
                    _gap(gaps, kind, "claims_checkpoint_chain_missing")
                    continue
                result[kind] = evidence.tools_custody(
                    base,
                    Path(manifest["originals"]["tools"]),
                    Path(manifest["originals"]["tools_before"]),
                    review["tools_decision"],
                )
            elif kind == "measure":
                measured, client = evidence.measure_original(
                    base, candidate, review["authorization_sha256"]
                )
                r.require(measured["scope"] == review["scope"], "claims_measured_pair")
                changed = r.claims_git(
                    "diff",
                    "--name-only",
                    measured["binding"]["source_revision"],
                    candidate["source_revision"],
                    "--",
                    *evidence.PRODUCT,
                )
                if disposition == "decline":
                    r.require(
                        not changed
                        and review["reconsider"] == TRIGGER
                        and review["progress_contract"] is None,
                        "claims_decline_applicability",
                    )
                    result["reconsider"] = TRIGGER
                else:
                    r.require(
                        changed and review["reconsider"] is None, "claims_adoption_applicability"
                    )
                result[kind] = measured
            elif kind == "pmcp":
                result[kind] = evidence.pmcp_checkpoint(base, candidate)
            elif "measure" in result:
                result[kind] = progress.verify_delivery(
                    base,
                    candidate,
                    measured,
                    client,
                    review["progress_contract"],
                    manifest["nodes"]["claims-progress"],
                )
            else:
                _gap(gaps, kind, "claims_measure_pair_missing")
            evidence.bound_files(base, review["files"][kind], FILES[kind])
        except FileNotFoundError:
            _gap(gaps, kind, "claims_original_body_missing")
    return result


def _date(ns: int) -> str:
    return datetime.fromtimestamp(ns // 10**9, tz=timezone.utc).date().isoformat()


def current_rows(inputs: dict, installed: dict, started_ns: int) -> list[dict]:
    """Keep current observations separate from the December 3 interim rows."""
    measured = inputs["measure"]
    scope = measured["scope"]
    candidate = installed["binding"]
    version = installed["versions"]
    runtime = (
        f"index-it-mcp {version['index-it-mcp']}, {' '.join(candidate['platform'])}, "
        f"Python {'.'.join(map(str, installed['python']))}, MCP {version['mcp']}"
    )

    def identity(binding: dict) -> dict:
        return {
            "document": r.CLAIMS_EVALUATION + "#candidate-compatibility-observations",
            **{
                key: binding[key]
                for key in (
                    "source_revision",
                    "verifier_revision",
                    "wheel_sha256",
                    "fixture_sha256",
                    "config_sha256",
                    "lock_sha256",
                )
            },
        }

    rows = []
    for protocol, cases, verdict in (
        (r.JULY, list(r.CLAIMS_DECLARATIONS), "Three correlated synchronous complete fixture hits"),
        (r.PMCP_PROTOCOL, ["november_fresh"], "Initialized session and fixture hit"),
    ):
        rows.append(
            {
                "date": _date(started_ns),
                "protocol": protocol,
                "client": "Raw STDIO wire-probe/0",
                "tier": "installed wheel",
                "runtime": runtime,
                "verdict": verdict,
                "cases": cases,
                "receipt": "wire.json",
                "receipt_sha256": installed["sha256"],
                **identity(candidate),
            }
        )
    if "pmcp" in inputs:
        pmcp = inputs["pmcp"]
        rows.append(
            {
                "date": _date(pmcp["completed_ns"]),
                "protocol": r.PMCP_PROTOCOL,
                "client": "PMCP 3.0.3",
                "tier": "packaged gateway",
                "runtime": runtime,
                "verdict": "After-TASKS checkpoint, gateway-local and forwarded cases",
                "cases": ["pmcp-after-tasks"],
                "receipt": "pmcp-after-tasks.json",
                "receipt_sha256": pmcp["receipt_sha256"],
                **identity(pmcp["binding"]),
            }
        )
    for key, tier, name in (
        ("measure", "native with instrumented backend", "client-progress.json"),
        ("progress", "native with installed product", "client-progress-delivered.json"),
    ):
        if key not in inputs:
            continue
        observation = inputs[key]
        rows.append(
            {
                "date": _date(observation["collected_ns"]),
                "protocol": r.JULY,
                "client": f"{scope['client']} {scope['version']}",
                "tier": tier,
                "runtime": f"{scope['reference']} whole-repository reindex",
                "verdict": f"{scope['disposition']} for this pair, {scope['reason'].replace('_', ' ')}",
                "cases": [scope["operation"]],
                "receipt": name,
                "receipt_sha256": observation["receipt_sha256"],
                **identity(observation["binding"]),
            }
        )
    return rows


def render_addendum(rows: list[dict], measured: dict) -> bytes:
    """Render the only permitted addition to the historical evaluation."""
    scope = measured["scope"]
    lines = [
        "",
        "<!-- V14 CLAIMS V2 START -->",
        "## Candidate compatibility observations",
        "",
        "| Date (UTC) | Protocol | Client | Runtime or operation | Evidence | Verdict | Receipt | Source | Wheel SHA-256 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    columns = (
        "date",
        "protocol",
        "client",
        "runtime",
        "tier",
        "verdict",
        "receipt",
        "source_revision",
        "wheel_sha256",
    )
    lines.extend("| " + " | ".join(row[key] for key in columns) + " |" for row in rows)
    lines.extend(
        [
            "",
            "The installed July calls cover " + ", ".join(rows[0]["cases"]) + ".",
            "The initialized November call covers " + ", ".join(rows[1]["cases"]) + ".",
            f"Measured fixture `{scope['fixture_sha256']}` and configuration `{scope['config_sha256']}`.",
            f"Default timeout {scope['default_timeout_ms']} ms, effective timeout {scope['effective_timeout_ms']} ms.",
            f"Token type {measured['token_type'] or 'absent'}. The baseline writer settled after {measured['writer_duration_ms']} ms.",
            *(
                f"{label.capitalize()} client outcome {observed['outcome']} at {observed['elapsed_ms']} ms. "
                f"Visible progress {observed['visible']}, deadline reset {observed['reset']}, "
                f"native token path {observed['token_path']}."
                for label, observed in sorted(measured["observations"].items())
            ),
            (
                "Reconsider on a change to client version, deadline or workload. Product behavior is unchanged."
                if scope["disposition"] == "decline"
                else "The installed product reproduced the measured benefit with the measurement adapter disabled."
            ),
            "July Tasks remain deferred. STDIO and multi-repository support remain beta, controlled rollout only.",
            "The December 3 observations remain historical. No release, deployment or broader support is implied.",
            "<!-- V14 CLAIMS V2 END -->",
            "",
        ]
    )
    return "\n".join(lines).encode()


def publication(revision: str, docs: dict, rows: list[dict], measured: dict) -> dict:
    """Check all seven published documents against the verified historical bytes."""
    result = {}
    for path in r.CLAIMS_DOCS:
        before = r.claims_git("show", f"HEAD:{path}")
        after = r.claims_git("show", f"{revision}:{path}")
        addition = render_addendum(rows, measured) if path == r.CLAIMS_EVALUATION else b""
        r.require(
            hashlib.sha256(before).hexdigest() == docs[path] and after == before + addition,
            "claims_successor_document",
        )
        result[path] = hashlib.sha256(after).hexdigest()
    return result


def reduce_final(projection: dict, manifest: dict, root: Path, inputs: dict) -> None:
    """Close only the matching decision after every mandatory reader succeeds."""
    projection["schema"] = "mcp_protocol_compatibility.v2"
    projection["successor"] = inputs
    if projection["gaps"]:
        return
    originals = projection["verified_originals"]
    installed = projection["integrated_wire"]
    required = {"tools", "measure"}
    if projection["pmcp_applicability"]["original_kind_replay_required"]:
        required.add("pmcp")
    r.require(
        set(originals) == set(r.CLAIMS_ORIGINALS)
        and originals["measure"]["disposition"] == "open"
        and originals["measure"]["note_custody"] == "original_bytes_and_chronology_checked"
        and "archived_full_verifier" in originals["tools"]
        and set(projection["reports"]) == set(r.claims_selectors("final", manifest))
        and projection["integrated_matrix"]["rows"] == 373
        and installed["binding"] == inputs["candidate"]
        and set(installed["observations"]) == set(r.CLAIMS_DECLARATIONS)
        and len(set(installed["observations"].values())) == 3
        and required <= inputs.keys(),
        "claims_incomplete_join",
    )
    measured = inputs["measure"]
    disposition = measured["scope"]["disposition"]
    if disposition == "decline":
        r.require(
            inputs.get("reconsider") == TRIGGER and "progress" not in inputs,
            "claims_decline_applicability",
        )
    else:
        r.require(disposition == "adopt" and "progress" in inputs, "claims_delivery_required")
        required.add("progress")
        traces = r.load(root / "pytest-claims-progress.json")["observations"]
        progress.races(traces, inputs["progress"]["contract"]["cases"], inputs["candidate"])
    wire = r.load(Path(manifest["replay"]["manifest"]).with_name("wire.json"))
    started = wire["started_ns"]
    marker = (root / "driver.started").stat().st_mtime_ns
    r.require(
        all(inputs[kind]["completed_ns"] <= marker for kind in required - {"tools"})
        and 0 < wire["elapsed_ns"] <= 300 * 10**9
        and marker <= started < started + wire["elapsed_ns"] <= time.time_ns()
        and len(
            {
                manifest["nonce"],
                inputs["candidate"]["nonce"],
                *(inputs[kind]["binding"]["nonce"] for kind in required - {"tools"}),
            }
        )
        == len(required) + 1,
        "claims_successor_chronology",
    )
    rows = current_rows(inputs, installed, started)
    projection["published_docs"] = publication(
        inputs["review_revision"], projection["docs"], rows, measured
    )
    projection["current_rows"] = rows
    projection["final_disposition"] = disposition


def verify_integrated_runner(root: Path, projection: dict) -> None:
    """A runner can stamp the integrated suite only after the driver has exited."""
    published = r.digest(r.private(root / "compatibility.json"))
    record = f"runs/{projection['nonce']}.json"
    head = r.claims_git("rev-parse", "refs/remotes/origin/main").decode().strip()
    expected = evidence.git_json(head, record)
    verification = root.parent / "verification"
    log_path = r.private(verification / "verification.log")
    r.require(
        expected
        == {
            "schema": "mcp_claims_runner.v1",
            "compatibility_sha256": published,
            "manifest_sha256": projection["manifest_sha256"],
            "verification_sha256": r.digest(r.private(verification / "verification.json")),
            "effective_suite_sha256": effective_suite_digest(projection),
            "log_sha256": r.digest(log_path),
        },
        "claims_integrated_stamp",
    )
    start, end = evidence.runner(root.parent, "CLAIMS")
    log = log_path.read_bytes().splitlines()
    marker = (root / "driver.started").stat().st_mtime_ns
    published_ns = (root / "compatibility.json").stat().st_mtime_ns
    r.require(
        start <= marker <= published_ns <= end
        and log.count(f"CLAIMS compatibility sha256 {published}".encode()) == 1,
        "claims_integrated_runner",
    )
    for group in projection["reports"]:
        r.require(
            marker
            <= r.private(root / f"pytest-{group}.json").stat().st_mtime_ns
            <= r.private(root / f"completion-{group}.json").stat().st_mtime_ns
            <= published_ns,
            "claims_group_chronology",
        )


def effective_suite_digest(projection: dict) -> str:
    """Bind the executable suite, selected nodes and resulting group reports."""
    driver = "scripts/check_mcp_protocol_phase.sh"
    return r.projection_digest(
        {
            "argv": ["bash", driver, "CLAIMS"],
            "driver_sha256": r.digest(Path(r.__file__).resolve().parents[1] / driver),
            "verifier_revision": projection["verifier_revision"],
            "nodes_sha256": projection["successor"]["nodes_sha256"],
            "reports": projection["reports"],
        }
    )
