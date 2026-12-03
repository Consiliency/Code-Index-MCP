"""Replay modified copies of genuine hosted witnesses through verify-full."""
import hashlib
import os
import subprocess
import sys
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

observed = []
for label, filename, select, mutate, predicate in plans:
    path = root / filename
    original = path.read_bytes()
    witness = r.load(path)
    suite = r.load(suite_path)
    frames = select(witness)
    for frame in frames:
        mutate(frame)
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
                frame["frame_sha256"] for frame in frames
            }),
            "rejection": predicate, "full_gate_exit": result.returncode,
        })
    finally:
        path.write_bytes(original)
        suite_path.write_bytes(suite_bytes)
untouched = verify()
assert untouched.returncode == 0 and untouched.stdout.strip() == "TOOLS verify-full passed"
assert r.digest(root / "tool-outcomes.json") == outcome_hash
r.publish(Path(sys.argv[1]), {
    "command": "verify-full", "controls": observed, "restored_full_gate_exit": untouched.returncode,
    "tool_outcomes_sha256": outcome_hash,
})
print(f"TOOLS full-gate controls rejected={len(observed)} restored=passed")
