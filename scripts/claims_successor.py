"""Versioned, offline join of independent CLAIMS inputs and integrated reports."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from . import claims_evidence as evidence
    from . import claims_progress as progress
    from . import collect_mcp_client_progress as collector
    from . import protocol_receipts as r
else:
    import claims_evidence as evidence
    import claims_progress as progress
    import collect_mcp_client_progress as collector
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
            *r.CLAIMS_DOCS,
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
                measured["package_version"] = r.wheel_version(
                    Path(r.load(base / "evidence/run.json")["wheel"])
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
                # Both captures are covered by the delivery receipt and the independent
                # file pins checked again below. Publish only their timing and outcomes.
                native = r.load(base / "native.json")
                backend = r.load(base / "backend.json")
                result[kind]["observation"] = {
                    **{
                        key: native[key]
                        for key in ("outcome", "elapsed_ms", "visible", "reset", "token_path")
                    },
                    "writer_duration_ms": collector.writer_duration_ms(backend["work"]),
                    "update_ms": [event["ms"] for event in backend["updates"]],
                }
            else:
                _gap(gaps, kind, "claims_measure_pair_missing")
            evidence.bound_files(base, review["files"][kind], FILES[kind])
        except FileNotFoundError:
            _gap(gaps, kind, "claims_original_body_missing")
    return result


def _date(ns: int) -> str:
    return datetime.fromtimestamp(ns // 10**9, tz=timezone.utc).date().isoformat()


def _runtime(observation: dict, platform: list[str]) -> str:
    versions = observation["versions"]
    return (
        f"index-it-mcp {versions['index-it-mcp']}, {' '.join(platform)}, "
        f"Python {'.'.join(map(str, observation['python']))}, MCP {versions['mcp']}"
    )


def _identity(binding: dict) -> dict:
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


def _report(root: Path, reports: dict, group: str) -> tuple[dict, dict]:
    """Use the admitted group's own UTC report date, including across midnight."""
    path = root / f"pytest-{group}.json"
    report = r.load(path)
    r.require(r.digest(path) == reports[group], "claims_row_report")
    return report, {
        "date": _date(path.stat().st_mtime_ns),
        "receipt": path.name,
        "receipt_sha256": reports[group],
    }


def _matrix_rows(root: Path, reports: dict, matrix: list[dict], installed: dict) -> list[dict]:
    """Project only fresh installed lexical cases from the verified cumulative matrix."""
    report, source = _report(root, reports, "claims-tools")
    candidate = installed["binding"]
    rows = []
    for protocol in ("2024-11-05", "2025-03-26", r.PMCP_PROTOCOL, r.JULY):
        name = f"tools-installed-{protocol}.json"
        path = root / name
        witness = r.load(path)
        cases = [
            row
            for row in matrix
            if row["protocol"] == protocol
            and row["fixture"] == "installed_lexical"
            and row["evidence_kind"] == "packaged_stdio"
        ]
        ids = [case["case_id"] for case in cases]
        r.require(
            ids
            and sorted(ids) == sorted(witness["cases"])
            and witness["protocol"] == protocol
            and witness["source_revision"] == candidate["source_revision"]
            and witness["wheel_sha256"] == candidate["wheel_sha256"]
            and r.digest(path) == report["witness_sha256"][name],
            "claims_candidate_matrix",
        )
        success = sum(case["is_error"] is False for case in cases)
        errors = sum(case["is_error"] is True for case in cases)
        faults = sorted(case["rpc_error_code"] for case in cases if case["is_error"] is None)
        modern = protocol == r.JULY
        rows.append(
            {
                **_identity(candidate),
                "date": source["date"],
                "protocol": protocol,
                "client": (
                    "Claude-shaped claude-code/2.1.321 metadata"
                    if modern
                    else "Raw STDIO tools-receipt/1"
                ),
                "tier": "installed wheel",
                "runtime": _runtime(
                    witness["sessions"]["ready"]["identity"], candidate["platform"]
                ),
                "launch": "index-it-mcp stdio",
                "capability": ("Discovery" if modern else "Initialize")
                + ", empty client capabilities, tool catalog and calls",
                "fixture": "Cold and ready disposable lexical repository, handshake gates",
                "verdict": f"Lexical hit, successful results {success}, expected tool errors {errors}, RPC errors "
                + ", ".join(map(str, faults)),
                "cases": ids,
                "receipt": name,
                "receipt_sha256": report["witness_sha256"][name],
                "report_sha256": source["receipt_sha256"],
            }
        )
    return rows


def _source_rows(root: Path, reports: dict, candidate: dict) -> list[dict]:
    """Credit the two distinct source processes exercised by the SDK smoke node."""
    wire, source = _report(root, reports, "claims-wire")
    tasks, task_source = _report(root, reports, "claims-task-races")
    storage, storage_source = _report(root, reports, "claims-legacy-storage")
    cases = r.TESTS["development_wire"]
    smoke = cases["development_child_identity"]
    development = wire["observations"].get(smoke)
    r.require(
        smoke in wire["cases"] and development is not None,
        "claims_source_smoke",
    )
    runtime = _runtime(development, candidate["platform"])
    common = {
        **source,
        "document": r.CLAIMS_EVALUATION + "#candidate-compatibility-observations",
        "source_revision": candidate["source_revision"],
        "verifier_revision": candidate["verifier_revision"],
        "lock_sha256": candidate["lock_sha256"],
        "wheel_sha256": None,
        "runtime": runtime,
        "tier": "development fixture",
    }
    child = {
        **common,
        "protocol": r.PMCP_PROTOCOL,
        "launch": "Python source child, mcp_server.cli.stdio_runner",
        "cases": [smoke],
    }
    rows = [
        {
            **child,
            "client": "Python ClientSession",
            "capability": "Initialize, optional reindex Tasks, structured tools and tasks/list",
            "fixture": "Registered repositories and unsupported sibling worktree",
            "verdict": "Status, lookup and search passed, sibling returned index_unavailable, empty task list",
        },
        {
            **child,
            "client": "Raw legacy Tasks mcpeval-task-client/0",
            "capability": "Empty client capabilities, task creation, list, get and result",
            "fixture": "Single-file reindex, 60000 ms task TTL",
            "verdict": "Completed, correlated result with one indexed file",
        },
        {
            **common,
            "protocol": r.JULY,
            "client": "Claude-shaped claude-code/2.1.321 metadata",
            "launch": "In-memory SDK streams",
            "capability": "Discovery and per-call version and capability checks",
            "fixture": "Omitted metadata fields, injected handler",
            "verdict": "Incomplete metadata rejected before tool dispatch",
            "cases": [
                cases[key]
                for key in (
                    "discover_missing_caps",
                    "discover_missing_version",
                    "modern_call_missing_metadata",
                )
            ],
        },
        {
            **common,
            "protocol": f"{r.JULY} discovery and {r.PMCP_PROTOCOL} fallback",
            "client": "Python ClientSession",
            "launch": "In-memory SDK streams",
            "tier": "synthetic peer",
            "capability": "Discovery, fallback and version retry",
            "fixture": "Unrecognized discovery, timeout and unsupported offer",
            "verdict": "Initialized fallback and corrected July offer observed",
            "cases": list(r.TESTS["synthetic_peer"].values()),
        },
    ]
    for protocol in r.LEGACY:
        inventory = cases[f"legacy_{protocol}"]
        parity = (
            "tests/test_mcp_task_result_contract.py::"
            f"test_task_result_matches_revision_specific_ordinary_projection[{protocol}]"
        )
        r.require(parity in tasks["cases"], "claims_source_tasks")
        fixture = {
            **common,
            "protocol": protocol,
            "client": "Raw legacy Tasks wire-test/0",
            "launch": "In-process SDK STDIO",
            "tier": "injected handler",
        }
        rows.extend(
            [
                {
                    **fixture,
                    "capability": "Initialize, tools and legacy Tasks",
                    "fixture": "November methods model with injected call_tool",
                    "verdict": "Negotiated requested revision and verified response envelopes",
                    "cases": [inventory],
                },
                {
                    **fixture,
                    **task_source,
                    "capability": "Optional reindex and write_summaries Tasks, tasks/result",
                    "fixture": "Injected reindex success and refusal, reverse retrieval order",
                    "verdict": "Both results matched ordinary calls with the correct task ID",
                    "cases": [parity],
                },
            ]
        )
    for node, report, reference, tool, fault in (
        (
            r._TASKS_DIRECTORY_PAIR,
            tasks,
            task_source,
            "reindex",
            "Injected directory indexing error",
        ),
        (
            r._TASKS_LOCKED_PAIR,
            storage,
            storage_source,
            "write_summaries",
            "SQLite lock and injected summary availability",
        ),
    ):
        r.require(node in report["cases"], "claims_source_tasks")
        rows.append(
            {
                **common,
                **reference,
                "protocol": r.PMCP_PROTOCOL,
                "client": "Raw legacy Tasks wire-test/0",
                "launch": "In-process SDK STDIO",
                "tier": "injected handler",
                "capability": f"Ordinary and task {tool}, tasks/result and tasks/get",
                "fixture": fault,
                "verdict": "Failed task returned the same sanitized dispatch error as the ordinary call",
                "cases": [node],
            }
        )
    return rows


def current_rows(
    inputs: dict, installed: dict, started_ns: int, root: Path, reports: dict, matrix: list[dict]
) -> list[dict]:
    """Keep current observations separate from the December 3 interim rows."""
    measured = inputs["measure"]
    scope = measured["scope"]
    candidate = installed["binding"]
    runtime = _runtime(installed, candidate["platform"])
    wheel = {**_identity(candidate), "runtime": runtime, "launch": "index-it-mcp stdio"}
    storage, storage_source = _report(root, reports, "claims-measure-storage")
    packaged = "tests/test_mcp_sync_cancellation.py::test_july_cancel_session"
    r.require(packaged in storage["observations"], "claims_packaged_storage")
    wire = {
        **wheel,
        "date": _date(started_ns),
        "client": "Raw STDIO wire-probe/0",
        "tier": "installed wheel",
        "receipt": "wire.json",
        "receipt_sha256": installed["sha256"],
    }
    rows = [
        {
            **wire,
            "protocol": r.JULY,
            "capability": "Empty capabilities, unsupported Tasks declaration and obsolete params.task",
            "fixture": "Same ordinary search_code hit in a disposable repository",
            "verdict": "Three synchronous complete results without task handles or related-task metadata",
            "cases": list(r.CLAIMS_DECLARATIONS),
        },
        {
            **wire,
            "protocol": r.PMCP_PROTOCOL,
            "capability": "Initialize with empty client capabilities and list tools",
            "fixture": "Fresh process and disposable repository",
            "verdict": "Initialized session and fixture hit",
            "cases": ["november_fresh"],
        },
        {
            **wire,
            "protocol": r.JULY,
            "capability": "Tools-only discovery, empty client capabilities",
            "fixture": "Disposable repository, sibling worktree and gated process",
            "verdict": "Offer retry, first call, search hit and miss, sibling refusal and synchronous mutations passed",
            "cases": [case for case in r.PACKAGED if case.startswith("july_")],
        },
        *_matrix_rows(root, reports, matrix, installed),
        *_source_rows(root, reports, candidate),
        {
            **wheel,
            **storage_source,
            "protocol": r.JULY,
            "client": "Raw STDIO wire-probe/0",
            "tier": "installed wheel",
            "capability": "Discovery, status and write_summaries",
            "fixture": "Fresh process and registered repository",
            "verdict": "Summary unavailable, status remained usable after late cancellation",
            "cases": [packaged],
        },
    ]
    if "pmcp" in inputs:
        pmcp = inputs["pmcp"]
        checkpoint = {
            **_identity(pmcp["binding"]),
            "date": _date(pmcp["completed_ns"]),
            "runtime": runtime,
            "receipt": "pmcp-after-tasks.json",
            "receipt_sha256": pmcp["receipt_sha256"],
        }
        rows.extend(
            [
                {
                    **checkpoint,
                    "protocol": r.PMCP_PROTOCOL,
                    "client": "PMCP 3.0.3",
                    "tier": "packaged gateway",
                    "launch": "pmcp gateway to index-it-mcp stdio",
                    "capability": "Forwarded legacy Tasks and gateway-local wrappers",
                    "fixture": "Open, gated and capacity sessions",
                    "verdict": "Polling, results, cancellation and capacity checked, local refusals stayed local",
                    "cases": ["open", "gated", "capacity"],
                },
                {
                    **checkpoint,
                    "protocol": r.PMCP_PROTOCOL,
                    "client": "Raw legacy Tasks tools-receipt/1",
                    "tier": "installed wheel",
                    "launch": "index-it-mcp stdio",
                    "capability": "Initialize, reindex task and result retrieval",
                    "fixture": "Gated file reindex with writer lock held",
                    "verdict": "Failed result matched ordinary reindex_failed with no mutation",
                    "cases": ["gated/paired_file_failure"],
                },
                {
                    **checkpoint,
                    "protocol": r.JULY,
                    "client": "Raw STDIO tools-receipt/1",
                    "tier": "installed wheel",
                    "launch": "index-it-mcp stdio",
                    "capability": "Discovery without Tasks",
                    "fixture": "Direct legacy task RPCs",
                    "verdict": "Get, result, list and cancel returned -32601",
                    "cases": [
                        f"gated/july_{method}" for method in ("get", "result", "list", "cancel")
                    ],
                },
            ]
        )
    native = {
        "protocol": r.JULY,
        "client": f"{scope['client']} {scope['version']}",
        "fixture": f"{scope['reference']} whole-repository reindex",
        "capability": f"July status, progress token {measured['token_type'] or 'absent'}",
        "cases": [scope["operation"]],
    }
    rows.append(
        {
            **native,
            **_identity(measured["binding"]),
            "date": _date(measured["collected_ns"]),
            "tier": "native with instrumented backend",
            "runtime": f"index-it-mcp {measured['package_version']}, "
            + " ".join(measured["binding"]["platform"]),
            "launch": "mcp_client_measurement_server.py over STDIO",
            "verdict": f"{scope['disposition']} for this pair, {scope['reason'].replace('_', ' ')}",
            "receipt": "client-progress.json",
            "receipt_sha256": measured["receipt_sha256"],
        }
    )
    if "progress" in inputs:
        delivered = inputs["progress"]
        observed = delivered["observation"]
        rows.append(
            {
                **native,
                **wheel,
                "date": _date(delivered["collected_ns"]),
                "tier": "native with installed product",
                "verdict": (
                    f"{observed['outcome']} in {observed['elapsed_ms']} ms, writer settled in "
                    f"{observed['writer_duration_ms']} ms, visible progress {observed['visible']}, "
                    f"deadline reset {observed['reset']}, token path {observed['token_path']}, "
                    f"updates {delivered['updates']}, first at {observed['update_ms'][0]} ms, "
                    f"last at {observed['update_ms'][-1]} ms"
                ),
                "receipt": "client-progress-delivered.json",
                "receipt_sha256": delivered["receipt_sha256"],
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
        "Dates are UTC. Group results use the report date, installed wire probes use the replay start,",
        "native observations use collection time and PMCP checks use checkpoint completion.",
        "Claude-shaped metadata identifies a test fixture. Only the native rows exercised the named client.",
        "",
        "| Date | Protocol | Client | Runtime | Launch | Capability | Fixture | Evidence | Verdict | Reference |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    columns = (
        "date",
        "protocol",
        "client",
        "runtime",
        "launch",
        "capability",
        "fixture",
        "tier",
        "verdict",
    )
    references = {}
    cases: dict[int, list[str]] = {}
    for row in rows:
        key = (row["receipt"], row["receipt_sha256"], row["source_revision"], row["wheel_sha256"])
        number = references.setdefault(key, len(references) + 1)
        cases.setdefault(number, []).extend(row["cases"])
        lines.append("| " + " | ".join(row[key] for key in columns) + f" | {number} |")
    lines.extend(["", "### Candidate evidence", ""])
    by_inventory: dict[tuple[str, ...], list[str]] = {}
    for (name, receipt, source, wheel), number in references.items():
        artifact = f"wheel `{wheel}`" if wheel else "source fixture"
        lines.append(f"{number}. `{name}` SHA-256 `{receipt}`, source `{source}`, {artifact}.")
        # The installed matrix repeats the same case IDs for each protocol.
        inventory = tuple(sorted(set(cases[number])))
        by_inventory.setdefault(inventory, []).append(str(number))
    lines.extend(["", "<details><summary>Verified cases by reference</summary>", ""])
    for inventory, numbers in by_inventory.items():
        names = ", ".join(f"`{name}`" for name in inventory)
        lines.append(f"- **{', '.join(numbers)}** — {names}")
    lines.extend(["", "</details>"])
    lines.extend(
        [
            "",
            f"Measured fixture `{scope['fixture_sha256']}` and configuration `{scope['config_sha256']}`.",
            f"Default timeout {scope['default_timeout_ms']} ms, effective timeout {scope['effective_timeout_ms']} ms.",
            f"Token type {measured['token_type'] or 'absent'}. The baseline writer settled after {measured['writer_duration_ms']} ms.",
            *(
                ["The tokenless baseline timed out while its writer was still draining."]
                if measured["token_type"] is None
                and measured["outcome"] == "timeout"
                and measured["writer_duration_ms"] > measured["elapsed_ms"] + 1
                else []
            ),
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
            "Other editors, runtimes and platforms remain untested. The local wheel provides no delivered release verdict.",
            "The December 3 observations remain historical. No release, deployment or broader support is implied.",
            "<!-- V14 CLAIMS V2 END -->",
            "",
        ]
    )
    return "\n".join(lines).encode()


def verify_publication(revision: str, head: str, projection: dict) -> None:
    """Check the separately landed publication only after the runner has finished."""
    inputs = projection["successor"]
    review = inputs["review_revision"]
    r.require(r.is_digest(revision, 40) and revision != review, "claims_publication_revision")
    r.claims_git("merge-base", "--is-ancestor", review, revision)
    r.claims_git("merge-base", "--is-ancestor", revision, head)
    r.require(
        not r.claims_git(
            "diff",
            "--name-only",
            review,
            revision,
            "--",
            *evidence.PRODUCT,
            "scripts",
            "tests",
            "specs",
        ),
        "claims_publication_candidate",
    )
    addition = render_addendum(projection["current_rows"], inputs["measure"])
    r.require(
        hashlib.sha256(addition).hexdigest() == projection["addendum_sha256"], "claims_addendum"
    )
    for path in r.CLAIMS_DOCS:
        before = r.claims_git("show", f"{projection['verifier_revision']}:{path}")
        after = r.claims_git("show", f"{revision}:{path}")
        r.require(
            hashlib.sha256(before).hexdigest() == projection["docs"][path]
            and after == before + (addition if path == r.CLAIMS_EVALUATION else b""),
            "claims_successor_document",
        )


def _group_chronology(
    root: Path, groups: Iterable[str], previous_ns: int, upper_ns: int
) -> list[dict]:
    """Bound every witness by the previous cleanup and its own group's report."""
    timeline = []
    for group in groups:
        report_ns = r.private(root / f"pytest-{group}.json").stat().st_mtime_ns
        completion_ns = r.private(root / f"completion-{group}.json").stat().st_mtime_ns
        r.require(previous_ns <= report_ns <= completion_ns <= upper_ns, "claims_group_chronology")
        entry: dict = {"group": group, "report_ns": report_ns, "completion_ns": completion_ns}
        if group == "claims-tools":
            witnesses = {
                name: r.private(root / name).stat().st_mtime_ns
                for name in sorted(r.CLAIMS_MATRIX_WITNESSES)
            }
            r.require(
                all(previous_ns <= ns <= report_ns for ns in witnesses.values()),
                "claims_matrix_chronology",
            )
            entry["witness_ns"] = witnesses
        timeline.append(entry)
        previous_ns = completion_ns
    return timeline


def _integrated_chronology(root: Path, manifest: dict, projection: dict) -> dict:
    """Pin original write times alongside the v2 nonce and digests, even during controls."""
    wire_path = Path(manifest["replay"]["manifest"]).with_name("wire.json")
    wire = r.load(wire_path)
    marker = r.private(root / "driver.started").stat().st_mtime_ns
    started = wire["started_ns"]
    elapsed = wire["elapsed_ns"]
    written = wire_path.stat().st_mtime_ns
    status = r.private(root / "replay.status").stat().st_mtime_ns
    published = root / "compatibility.json"
    upper = time.time_ns()
    if published.exists():
        upper = min(upper, r.private(published).stat().st_mtime_ns)
    r.require(
        r.digest(wire_path) == projection["integrated_wire"]["sha256"]
        and type(started) is int
        and type(elapsed) is int
        and 0 < elapsed <= 300 * 10**9
        and 0 < marker <= started < started + elapsed <= written <= status <= upper,
        "claims_replay_chronology",
    )
    # The control runs while its own report (and any following groups) is pending.
    groups = (g for g in r.claims_selectors("final", manifest) if g in projection["reports"])
    return {
        "marker_ns": marker,
        "started_ns": started,
        "finished_ns": started + elapsed,
        "wire_ns": written,
        "status_ns": status,
        "groups": _group_chronology(root, groups, status, upper),
    }


def reduce_final(
    projection: dict, manifest: dict, root: Path, inputs: dict, matrix: list[dict]
) -> None:
    """Close only the matching decision after every mandatory reader succeeds."""
    projection["schema"] = "mcp_protocol_compatibility.v2"
    projection["successor"] = inputs
    if "integrated_wire" in projection:
        projection["chronology"] = _integrated_chronology(root, manifest, projection)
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
        and projection["integrated_matrix"]["rows"] == len(matrix) == 373
        and projection["integrated_matrix"]["sha256"] == r.projection_digest(matrix)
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
    chronology = projection["chronology"]
    r.require(
        all(
            inputs[kind]["completed_ns"] <= chronology["marker_ns"] for kind in required - {"tools"}
        )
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
    rows = current_rows(
        inputs, installed, chronology["started_ns"], root, projection["reports"], matrix
    )
    projection["addendum_sha256"] = hashlib.sha256(render_addendum(rows, measured)).hexdigest()
    projection["current_rows"] = rows
    projection["final_disposition"] = disposition


def verify_integrated_runner(root: Path, projection: dict) -> None:
    """A runner can stamp the integrated suite only after the driver has exited."""
    published = r.digest(r.private(root / "compatibility.json"))
    record = f"runs/{projection['nonce']}.json"
    head = r.claims_git("rev-parse", "refs/remotes/origin/main").decode().strip()
    expected = evidence.git_json(head, record)
    revision = expected.get("publication_revision")
    verification = root.parent / "verification"
    log_path = r.private(verification / "verification.log")
    r.require(
        expected
        == {
            "schema": "mcp_claims_runner.v2",
            "publication_revision": revision,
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
    chronology = projection["chronology"]
    marker = r.private(root / "driver.started").stat().st_mtime_ns
    status = r.private(root / "replay.status").stat().st_mtime_ns
    published_ns = (root / "compatibility.json").stat().st_mtime_ns
    r.require(
        start <= marker == chronology["marker_ns"]
        and status == chronology["status_ns"]
        and published_ns // 1000 <= end // 1000
        and log.count(f"CLAIMS compatibility sha256 {published}".encode()) == 1,
        "claims_integrated_runner",
    )
    # Reconciliation has already re-read the wire and matched the published
    # inventory. Recheck the serial stages against the actual publication time.
    groups = (entry["group"] for entry in chronology["groups"])
    r.require(
        _group_chronology(root, groups, status, published_ns) == chronology["groups"],
        "claims_group_chronology",
    )
    verify_publication(revision, head, projection)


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
