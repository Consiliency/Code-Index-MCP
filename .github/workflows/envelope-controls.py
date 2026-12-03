"""Replay modified copies of genuine hosted witnesses through verify-full."""
import hashlib
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

from scripts import protocol_receipts as r

root = Path(os.environ["MCP_TOOLS_EVIDENCE_ROOT"])
manifest = Path(os.environ["MCP_TOOLS_RUN_MANIFEST"])
command = [
    sys.executable, "scripts/protocol_receipts.py", "verify-full",
    "--phase", "TOOLS", "--manifest", str(manifest), "--root", str(root),
]
suite_path = root / "tools-pytest.json"
suite_bytes = suite_path.read_bytes()
outcome_hash = r.digest(root / "tool-outcomes.json")

def verify():
    return subprocess.run(command, capture_output=True, text=True, timeout=55, check=False)

def seal(value, field):
    value[field] = r.projection_digest({key: item for key, item in value.items() if key != field})

def replace(path, value):
    path.unlink()
    r.publish(path, value)

def contradictory(case):
    case.update(result_present=False, structured_present=False, rpc_error_code=-32602)

def outcome_shape(case):
    case["payload"] = [case["payload"]]

def no_reply_metadata(case):
    for field in ("result_present", "structured_present", "rpc_error_code"):
        case.pop(field)

def inject_schema(case):
    case["schema"] = "mcp_protocol_tools_injected_effect.v1"

def reverse_catalog(case):
    case["available_tools"].reverse()

def omit_text_comparison(case):
    case.pop("text_matches")

plans = []
for scope, change in (("file", contradictory), ("directory", no_reply_metadata)):
    plans.append((
        f"cancelled-owner-{scope}", f"tools-reindex-cancelled-owner-{scope}.json",
        lambda witness: [shape["case"] for shape in witness["shapes"].values()],
        change, "tools_case_envelope",
    ))
for era in (r.PMCP_PROTOCOL, r.JULY):
    for boundary, change in (
        ("admission", no_reply_metadata),
        ("publication", contradictory),
        ("file_history_fault", outcome_shape),
    ):
        plans.append((
            f"{era}-ordinary-{boundary}", f"tools-reindex-owner-{era}-{boundary}.json",
            lambda witness: [witness["case"]], change, "tools_case_envelope",
        ))
    for label, family, case_id, change, predicate in (
        ("packaged-schema-tag", "installed", "tools.unknown_name.sync.unknown",
         inject_schema, "tools_packaged_case_contract"),
        ("packaged-catalog-order", "installed", "tools.unknown_name.sync.unknown",
         reverse_catalog, "tools_case_envelope"),
        ("packaged-denial-text-false", "installed", "tools.unknown_name.sync.handshake_required",
         lambda case: case.update(text_matches=False), "tools_case_envelope"),
        ("packaged-denial-text-missing", "installed", "tools.unknown_name.sync.handshake_required",
         omit_text_comparison, "tools_case_envelope"),
        ("packaged-denial-durable-files", "installed", "tools.reindex.sync.packaged_handshake_required",
         lambda case: case["payload"].update(durable_files=1), "tools_output_schema"),
        ("shared-denial-indexed-files", "shared-dispatch", "tools.reindex.sync.handshake_required",
         lambda case: case["payload"].update(indexed_files=1), "tools_output_schema"),
        ("transition-write-claim", "scope-refusals", "tools.reindex.sync.generation_unavailable",
         lambda case: case["payload"].update(summaries_written=1), "tools_output_schema"),
        ("scope-write-claim", "scope-refusals", "tools.reindex.sync.conflicting_scope",
         lambda case: case["payload"].update(mutation_performed=True), "tools_output_schema"),
    ):
        plans.append((
            f"{era}-{label}", f"tools-{family}-{era}.json",
            lambda witness, key=case_id: [witness["cases"][key]], change, predicate,
        ))
for label, file, case_id, updates, failure in (
    ("structured-success", f"tools-installed-{r.JULY}.json",
     "tools.reindex.sync.file", {"rpc_error_code": -32601}, "tools_case_envelope"),
    ("rpc-fault", f"tools-installed-{r.PMCP_PROTOCOL}.json",
     "tools.unknown_method.sync.unknown", {"structured_present": True}, "tools_case_envelope"),
    ("handshake-denial", f"tools-installed-{r.JULY}.json",
     "tools.unknown_name.sync.handshake_required", {"structured_present": False}, "tools_case_envelope"),
    ("task-admission", f"tools-effects-{r.PMCP_PROTOCOL}.json",
     "tools.reindex.task.file_admission", {"rpc_error_code": -32602}, "tools_case_envelope"),
    ("text-error", f"tools-shared-dispatch-{r.JULY}.json",
     "tools.reindex.sync.invalid_argument", {"result_present": False}, "tools_shared_dispatch_text_outcome"),
):
    plans.append((
        label, file, lambda witness, key=case_id: [witness["cases"][key]],
        lambda case, changes=updates: case.update(changes), failure,
    ))

for era in (r.PMCP_PROTOCOL, r.JULY):
    for slug, tool in (("search-timeout", "search_code"), ("sample-mixed", "summarize_sample")):
        filename = f"tools-{slug}-{era}.json"
        case_id = f"tools.{tool}.sync.{slug.replace('-', '_')}"
        for label, select, change, predicate in (
            ("missing-singular", lambda witness: [witness],
             lambda witness: witness.pop("case"), "tools_nested_failure_case"),
            ("empty-alternate", lambda witness: [witness],
             lambda witness: witness.update(cases={}), "tools_nested_failure_cases"),
            ("wrong-alternate-id", lambda witness: [witness],
             lambda witness: witness.update(cases={"tools.wrong.sync.outcome": witness["case"]}),
             "tools_nested_failure_cases"),
            ("extra-alternate-row", lambda witness: [witness],
             lambda witness, key=case_id: witness.update(cases={
                 key: witness["case"], "tools.wrong.sync.outcome": witness["case"],
             }), "tools_nested_failure_cases"),
            ("contradictory-singular-genuine-alternate",
             lambda witness, key=case_id: [
                 witness.setdefault("cases", {key: deepcopy(witness["case"])}) and witness["case"]
             ], contradictory, "tools_case_envelope"),
            ("genuine-singular-contradictory-alternate",
             lambda witness, key=case_id: [
                 witness.setdefault("cases", {key: deepcopy(witness["case"])})[key]
             ], contradictory, "tools_nested_failure_cases"),
        ):
            plans.append((f"{era}-{slug}-{label}", filename, select, change, predicate))
    file_key = "tools.reindex.sync.file"
    staged_key = "tools.reindex.sync.staged_full"
    filename = f"tools-installed-{era}.json"
    for target, donor in ((file_key, staged_key), (staged_key, file_key)):
        donor_case = r.load(root / filename)["cases"][donor]
        variant = target.rsplit(".", 1)[1]
        plans.append((
            f"{era}-{variant}-payload-substitution", filename,
            lambda witness, key=target: [witness["cases"][key]],
            lambda case, replacement=donor_case: case.update(payload=replacement["payload"]),
            "tools_installed_reindex_outcome",
        ))
        plans.append((
            f"{era}-{variant}-missing-row", filename, lambda witness: [witness],
            lambda witness, key=target: witness["cases"].pop(key), "tools_installed_cases",
        ))

    def swap_reindex_requests(witness):
        first = witness["cases"][file_key]
        second = witness["cases"][staged_key]
        for field in ("request_id", "response_id"):
            first[field], second[field] = second[field], first[field]
        return [first, second]

    def swap_reindex_frames(witness):
        cases = witness["cases"]
        cases[file_key], cases[staged_key] = cases[staged_key], cases[file_key]
        return []

    plans.extend((
        (f"{era}-installed-reindex-request-identities-swapped", filename,
         swap_reindex_requests, lambda case: None, "tools_installed_reindex_outcome"),
        (f"{era}-installed-reindex-frames-swapped", filename,
         swap_reindex_frames, lambda case: None, "tools_installed_reindex_outcome"),
        (f"{era}-installed-empty-rows", filename, lambda witness: [witness],
         lambda witness: witness.update(cases={}), "tools_installed_cases"),
    ))

observed = []
for label, filename, select, mutate, predicate in plans:
    path = root / filename
    original = path.read_bytes()
    witness = r.load(path)
    suite = r.load(suite_path)
    frames = select(witness)
    for frame in frames:
        mutate(frame)
        if frame is not witness:
            seal(frame, "frame_sha256")
    seal(witness, "projection_sha256")
    try:
        replace(path, witness)
        suite["witness_sha256"][filename] = r.digest(path)
        replace(suite_path, suite)
        result = verify()
        if result.returncode != 1 or result.stderr.strip() != f"TOOLS receipt rejected ({predicate})":
            raise SystemExit(f"Unexpected full-gate result for {label}: {result.returncode} {result.stderr.strip()}")
        observed.append({
            "case": label, "witness": filename, "original_sha256": hashlib.sha256(original).hexdigest(),
            "mutated_sha256": r.digest(path), "mutated_frame_sha256": sorted({
                frame["frame_sha256"] for frame in frames if frame is not witness
            }),
            "rejection": predicate, "full_gate_exit": result.returncode,
        })
    finally:
        path.write_bytes(original)
        suite_path.write_bytes(suite_bytes)
untouched = verify()
assert untouched.returncode == 0 and untouched.stdout.strip() == "TOOLS verify-full passed"
assert r.digest(root / "tool-outcomes.json") == outcome_hash
rows = r.load(root / "tool-outcomes.json")["case_index"]
rows_sha256 = r.projection_digest(rows)
assert len(rows) == 373
assert rows_sha256 == "c45e3a0d7ba2c9d6c763b195a983a643458c3f988e8360e4577d1be3a426e9ee"
restored_rows = [
    row for row in rows if row["protocol"] in (r.PMCP_PROTOCOL, r.JULY) and row["case_id"] in {
        "tools.search_code.sync.search_timeout", "tools.summarize_sample.sync.sample_mixed",
        "tools.reindex.sync.file", "tools.reindex.sync.staged_full",
        "tools.reindex.sync.packaged_handshake_required",
    }
]
assert len(restored_rows) == 10
r.publish(Path(sys.argv[1]), {
    "command": "verify-full", "controls": observed, "restored_full_gate_exit": untouched.returncode,
    "tool_outcomes_sha256": outcome_hash,
    "case_index_sha256": rows_sha256,
    "restored_rows": restored_rows,
})
print(f"TOOLS full-gate controls rejected={len(observed)} restored=passed")
