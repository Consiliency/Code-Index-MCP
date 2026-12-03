"""Exercise F003 controls against the sealed index and retained R4 receipts."""

import argparse
from copy import deepcopy
from dataclasses import asdict
import json
import tempfile
from pathlib import Path
from typing import Callable

from scripts import protocol_receipts as receipts


def check_controls(root: Path, upstream: dict, *, expiry_digest: str) -> dict[str, str]:
    index = receipts.load(root / "task-case-index.json")
    rows = index["cases"]
    pmcp = receipts.load(root / "pmcp-after-tasks.json")
    frozen = upstream["case_index"]
    manifest = index["binding"]
    expiry = receipts.verify_tasks_final_expiry(root, manifest, expiry_digest)
    receipts.verify_tasks_index_semantics(rows, pmcp, frozen, expiry_present=True)
    receipts.verify_tasks_index_rows(rows, rows, root)
    rejected = {}

    def reject(label: str, code: str, check: Callable[[], None]) -> None:
        try:
            check()
        except receipts.ReceiptError as error:
            if str(error) != code:
                raise
        else:
            raise receipts.ReceiptError(f"accepted follow-up control: {label}")
        rejected[label] = code

    def omit(label: str, predicate: Callable[[dict], bool]) -> None:
        altered = [row for row in rows if not predicate(row)]
        assert len(altered) < len(rows)
        reject(label, "tasks_index_applicable", lambda: receipts.verify_tasks_index_semantics(
            altered, pmcp, frozen, expiry_present=True,
        ))

    for case_id in (
        "TASKS.tasks/cancel.task.cancel_repeat",
        "TASKS.tasks/result.task.safe_error",
        "TASKS.tasks/result.task.expired",
        "TASKS.write_summaries.task_result.zero_work",
        "TASKS.reindex.task.checkpoint_owner",
    ):
        omit(case_id, lambda row: row["case_id"] == case_id)
    for fixture in (receipts._TASKS_GATE_FIXTURE, "gated/forbidden_task"):
        omit(fixture, lambda row: row["fixture_variant"] == fixture)
    for variant in ("busy", "file", "directory"):
        fixture = receipts._TASKS_BUSY_PAIR.replace("[busy]", f"[{variant}]")
        omit(f"omit_reindex_pair_{variant}", lambda row: (
            row["fixture_variant"] == fixture
            and row["case_id"] == "TASKS.reindex.task_result.worker_error"
        ))

    signed = [
        requirement for requirement in receipts.tasks_index_requirements(expiry_present=True)
        if requirement.evidence_kind and requirement.receipt != receipts._TASKS_EXPIRY_RECEIPT
    ]
    for requirement in signed:
        fixture = requirement.fixture
        assert fixture is not None
        variant = fixture.rsplit("::", 1)[-1]
        omit(f"omit_signed:{variant}", lambda row: (
            row["case_id"] == requirement.case_id and row["fixture_variant"] == fixture
        ))

    def substitute(target: str, sibling: str, case_id: str) -> None:
        altered = deepcopy(rows)
        target_row = next(row for row in altered if
                          row["fixture_variant"] == target and row["case_id"] == case_id)
        sibling_row = next(row for row in rows if row["fixture_variant"] == sibling
                           and row["case_id"] == case_id)
        target_row.update({field: sibling_row[field] for field in
                           ("witness_ids", "evidence_kind", "receipt", "receipt_sha256", "tools_parity")})
        reject(f"substitute_signed:{target.rsplit('::', 1)[-1]}", "tasks_index_applicable",
               lambda: receipts.verify_tasks_index_semantics(altered, pmcp, frozen, expiry_present=True))

    safe_case = "TASKS.tasks/result.task.safe_error"
    substitute(f"{receipts._TASKS_SAFE_WIRE}[object]", "gated/safe_fault_result", safe_case)
    substitute(receipts._TASKS_REVERSE_WIRE, f"{receipts._TASKS_SAFE_WIRE}[false]", safe_case)
    for variant, outcome in (("writer-busy", "writer_busy"), ("rebuild-fenced", "rebuild_in_progress")):
        substitute(f"{receipts._TASK_SUMMARY_PREFIX}[{variant}]",
                   f"{receipts._TASK_SUMMARY_PAIR_PREFIX}[{variant}]",
                   f"TASKS.write_summaries.task_result.{outcome}")

    # Materialize the R4 projection without its follow-up row. Final expiry
    # verification must still reject when presented with the historic inventory.
    with tempfile.TemporaryDirectory(prefix="tasks-final-expiry-") as scratch:
        historic = Path(scratch)
        historic_index = {
            **index,
            "cases": [row for row in rows if row["receipt"] != receipts._TASKS_EXPIRY_RECEIPT],
            "applicability": [
                asdict(requirement)
                for requirement in receipts.tasks_index_requirements(expiry_present=False)
            ],
        }
        receipts.publish(historic / "task-case-index.json", historic_index)
        reject("expiry_omitted_after_historic_projection", "tasks_expiry_missing",
               lambda: receipts.verify_tasks_evidence(
                   historic / "manifest.json", historic, manifest, upstream,
                   project=True, expiry_digest=expiry_digest,
               ))
        receipts.publish(historic / receipts._TASKS_EXPIRY_RECEIPT,
                         {**expiry, "recorded_at": "2026-12-03T13:14:56+00:00"})
        reject("expiry_substituted_with_valid_trace", "tasks_expiry_digest",
               lambda: receipts.verify_tasks_final_expiry(historic, manifest, expiry_digest))

    def change_row(label: str, fixture: str, code: str, mutate: Callable[[dict], None]) -> None:
        altered = deepcopy(rows)
        mutate(next(row for row in altered if row["fixture_variant"] == fixture))
        reject(label, code, lambda: receipts.verify_tasks_index_rows(altered, rows, root))

    waiting = receipts._TASK_WRITER_PREFIX + "[waiting-writer]"
    late = receipts._TASK_WRITER_PREFIX + "[late-finalizer]"
    waiting_ids = next(row["witness_ids"] for row in rows if row["fixture_variant"] == waiting)
    change_row("substitute_waiting_for_late_finalizer", late, "tasks_index_witness",
               lambda row: row.update(witness_ids=waiting_ids))

    change_row("reindex_pair_without_ordinary", receipts._TASKS_BUSY_PAIR, "tasks_index_scope",
               lambda row: row["observation"].update(ordinary_witness=None))
    change_row("scoped_criterion", "gated/authorized", "tasks_index_criterion",
               lambda row: row.update(criterion="EC-TASKS-7"))
    change_row("polling_attributed_to_rpc", next(row["fixture_variant"] for row in rows
               if row["fixture_variant"].endswith("[polling-only]")), "tasks_index_protocol",
               lambda row: row.update(protocol="2025-11-25"))
    budget = next(row["fixture_variant"] for row in rows
                  if row["fixture_variant"] in receipts._TASK_SUMMARY_BUDGET_CASES
                  and row["case_id"] == "TASKS.write_summaries.task_result.partial_commit")
    change_row("budget_omits_injected_seam", budget, "tasks_index_kind",
               lambda row: row["injected_components"].pop())
    change_row("budget_attempt_trace_as_storage", budget, "tasks_index_scope",
               lambda row: row["observation"]["observers"]["independent_storage"].append(
                   "routes.*.attempts"))
    for field, value in (
        ("response", 3),
        ("task_sha256", "0" * 64),
        ("clock_ms", 999),
        ("result_present", True),
    ):
        altered = deepcopy(expiry)
        altered["trace"][-1][field] = value
        reject(f"expiry_wrong_{field}", "tasks_expiry",
               lambda: receipts.verify_tasks_expiry(altered, manifest))
    return rejected


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sealed_root", type=Path)
    parser.add_argument("tools_outcomes", type=Path)
    parser.add_argument("ledger", type=Path)
    args = parser.parse_args()
    upstream = receipts.load(args.tools_outcomes)
    receipts.require(receipts.digest(args.tools_outcomes) == receipts.TASKS_UPSTREAM_INPUTS["tool_outcomes"],
                     "tasks_followup_tools_input")
    ledger = json.loads(args.ledger.read_text())["entry"]
    expiry_digest = ledger["receipt_sha256"][receipts._TASKS_EXPIRY_RECEIPT]
    receipts.require(
        receipts.digest(args.sealed_root / "task-case-index.json")
        == ledger["receipt_sha256"]["task-case-index.json"],
        "tasks_followup_index_digest",
    )
    print(json.dumps(check_controls(args.sealed_root, upstream, expiry_digest=expiry_digest),
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
