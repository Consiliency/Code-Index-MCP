# Offline v14 verification work, 12 December 2026

Base `a178e8a83e4d33dc49d0ff933867f9696f91537c`. This is an implementation plan for the verifier. The signed [v14 roadmap](../specs/phase-plans-v14.md), [D1–D5](../specs/phase-plans-v14-review/decisions-r3.md) and the [CLAIMS evidence contract](phase-plan-v14-CLAIMS.md) remain authoritative. This work grants no execution authority, product acceptance or support change.

## Sequence

1. Preserve the historical TASKS collection and X2 seal. Bind the successor inventory to a reviewed revision, the selected groups and their exact sorted node IDs. Check every group with serial collection before running any test, installed replay or consumer. Compare the execution reports again. Cover additions, omissions, duplicate IDs, stale versions and selection drift.
2. Keep the v1 reader and its open result. Introduce a separately versioned final manifest with distinct original, measured, changed-consumer and delivered-product inputs. Reuse the existing WIRE, TOOLS, TASKS, MEASURE and integrated group validators. Verify independent expected identities, original bodies, runner/log bindings, chronology and candidate applicability. Preserve the original offline MEASURE disposition and its original note.
3. Compute the successor disposition only from validated inputs. A measured decline needs its exact pair, reason, reconsideration condition and unchanged product. Adoption needs measured benefit, a matched delivered observation without the adapter and a landed emitting-race proof. Recompute the PMCP obligation from Git and require the real after-TASKS checkpoint for changes. Leave missing bodies, unreviewed custody and unavailable product verifiers open. Reject malformed or contradictory evidence.
4. Bind dated current rows to a separate exact document projection. Preserve the seven historical blocks, surrounding text, evidence tiers, D5 deferrals and deployment limits. Use one final check for the Python CLI and the shell driver. Keep synthetic tests outside operational admission and never issue a runner stamp from the verifier.
5. Run bounded offline controls for both decisions, open inputs and mutations, plus targeted historical checks, shell syntax and diff hygiene. Record the verification boundary and remaining dependencies here.

## Evidence needed for operational use

The WIRE lead retains the original installed bundle and runner. The TOOLS lead supplies the original before, ordinary after, retrospective pair, full job archive, approved manifests and the scoped timing and landed-byte decision. The MEASURE lead retains the original note with its timestamp and original captures, and owns any separately authorized native run with independent status, deadline and writer observations. CLAIMS requires a newly admitted integrated wheel, exact groups, matching publication and runner evidence. An adopted result also requires a reviewed PROGRESS implementation and original delivery proof. No client call, model use, paid action, heavy suite, wheel build or change to signed or owner records is planned here.

## Implemented verifier contract

### Execution and preflight

The existing version 1 schemas and historical TASKS hashes remain available. For a new TASKS run use `mcp_protocol_run.v2` with the existing fields and `inventory_revision` equal to the full base SHA above. The verifier must descend from that revision. The two changed groups are `task-controls` (50 items) and `task-docs` (9). The other four keep their expected SHA-256. All six groups are collected serially into audited disposable scratch before the marker, with another inventory comparison during execution and on receipt intake. `TASKS --pmcp-after-tasks` selects just the real gateway checkpoint after admission and collection. It does not generate a full TASKS exit.

A newer MEASURE runtime uses `mcp_protocol_run.v2` with the existing fields, the original accepted WIRE pin and a separate `qualified_wire` object containing `root` and `review_revision`. The latter selects a reviewed `measure-wire.json` with schema `mcp_qualified_wire.v1` and a `receipts` map of original WIRE bodies and runner hashes. Its source, lock, installed wheel, platform and owner must match MEASURE. Put the exact UTF-8 rendered MEASURE note with a final newline in private `note.md` alongside the new `evidence/` directory before starting the driver. Preserve original timestamps. The old note stays in its historical document.

### Separate decisions and original bodies

Final `mcp_claims_run.v2` retains the v1 final fields, including the complete historical `originals`, independent `replay` and exact sorted `nodes`. It adds one `successor` object. Use a full Git SHA for `review_revision` and absolute private directories for `tools`, `measure`, applicable `pmcp` and applicable `progress`. Use JSON null for an absent input. No directories may overlap each other or the historical evidence. Missing mandatory bodies stay open. Inapplicable slots must be null. Historical #173 still has the original runner exit 1 and open disposition.

Approval is an independent input. This design assumes a trusted full-history checkout with a genuine reviewed `refs/remotes/origin/main`. The offline reader neither fetches that ref nor authenticates the remote or reviewer. The expected records are Git blobs under `docs/status/evidence/v14-claims/`. No such approval is issued here. The review commit follows the replay candidate with unchanged runtime, scripts, tests and specs. At that revision, `successor.json` has schema `mcp_claims_review.v1` and the following fields.

- `candidate` is the installed replay binding plus `candidate_tree`. `nodes_sha256` is the canonical projection digest of the complete group-to-nodes map. Actual collection must match before replay.
- `files` maps each required slot to exact relative paths and SHA-256 values. The authoritative file sets are in [claims_successor.py](../scripts/claims_successor.py) and [claims_evidence.py](../scripts/claims_evidence.py). `tools_decision` binds the exact reviewed and landed trees, original checkpoints, case index and limited timing exception. TOOLS needs the original run and WIRE manifests, ordinary and retrospective PMCP checks, archive and retained installation for independent schema comparison.
- `scope` is the verified measured pair from `claims_measured_scope`. `authorization_sha256` binds the separately approved original native authorization file. Read the original storage, client and replay bodies, custody markers, controls, note and runner. A decline requires an unchanged product tree and `reconsider` equal to `repeat_on_client_version_deadline_or_workload_change`. Otherwise `reconsider` is null.
- Recompute PMCP applicability against the #175 landing. A changed boundary requires a fresh TASKS after-tasks receipt, matching case report and independently recorded runner on the candidate wheel.
- `progress_contract` is null on decline. Adoption requires a reviewed product selector, verifier, invocation and complete case map, a separate installed delivery with the measurement adapter disabled and matching native benefit, storage and deadline observations. [claims_progress.py](../scripts/claims_progress.py) defines the expected captures and traces. Both the original and integrated groups must prove request and token correlation through drain, including cancel, completion, failure, backpressure and no-token schedules.

### Publication and runner custody

Keep the candidate checkout and its seven historical documents unchanged through pre-run approval. After capture, use `render_addendum(inventory["current_rows"], inventory["successor"]["measure"])` from `scripts/claims_successor.py` on the resulting `compatibility.json`. Check the bytes against `addendum_sha256`. The inventory keeps December 3 rows separate from the candidate. Installed lexical cases come from the verified matrix and its fresh witness hashes. Source SDK, raw task and injected handler results cite their own passing groups. Dates use UTC report completion for groups, replay start for wire, checkpoint completion for PMCP and collection time for native calls. These dates can differ.

The shell uses the same reducer as `reconcile-integrated` and prints the validated compatibility digest for its outer runner. Only that runner can record the suite completion. After the run, the reviewed publication must descend from the approval revision, preserve product, scripts, tests and specs, and append only the exact generated bytes to the evaluation among the seven documents. Read-only final reconciliation from the candidate checkout requires the original sibling `verification/verification.json` and `verification/verification.log` and a separately landed `runs/<nonce>.json` at the trusted main tip. Its schema is `mcp_claims_runner.v2`. It pins the full `publication_revision` on that history and binds `manifest_sha256`, `compatibility_sha256`, `verification_sha256`, `log_sha256` and `effective_suite_sha256`. The last digest covers exact argv, driver bytes, verifier revision, node inventory digest and completed group reports. The log must carry the compatibility digest exactly once. The driver never creates a runner attestation. The inventory alone cannot establish publication or final acceptance.

## Verification boundary on 12 December

The offline checks use the locked Python 3.14 environment and the current worktree source, with serial pytest, plugin auto-loading disabled and no coverage measurement. The two positive entrypoint fixtures use synthetic private roots and test-only replacements for unavailable historical bodies, Git approvals, installed replay, checkpoint and suite producers. They exercise the actual shell and CLI, reducer, scoped native decision, custody checks, document comparison, race and delivery readers. The storage fixture uses a reduced case inventory. The unmodified operational CLI rejects these fixtures. No production switch permits fixture credit.

The review of the hosted TOOLS exporter at `origin/t3/tools-172-mixed-sample-qualification:.github/workflows/tools-candidate.sh` found that its archive explicitly excludes the TOOLS run manifest. Recover the independent original and candidate WIRE manifest and retained installation from custody before trying to qualify that archive. An inferred manifest cannot satisfy the suite binding. The original installed WIRE bundle, TOOLS checkpoint family, #173 timestamped note and original receipts were unavailable for this work.

No native authorization, measurement, delivered PROGRESS implementation or producer, applicable new gateway run, reviewed publication, integrated installed candidate or runner stamp was supplied. The original verifier-only base matched #175. Runtime edits in the combined branch require a fresh after-TASKS PMCP checkpoint on the candidate wheel. No real client, model, service, wheel build or full suite was run. Final acceptance stays open.

Focused result on Python 3.14.10 with pytest 9.0.3 was **101 passed** across `tests/test_claims_successor.py`, `tests/test_mcp_protocol_receipts.py`, the TASKS protocol, evaluation surface and evidence docs modules and the edited-claim cases from `tests/docs/test_mcp_measure_note.py`. Actual serial collection matched all six expected TASKS inventories. The collection check ran no test bodies. The ordinary coverage floor and signed gates are unchanged.

## Integration controls

The runtime edits after the base now trigger a fresh PMCP checkpoint. A reviewed
PROGRESS file set includes its own `native-authorization.json` bound to the
installed launcher, run nonce, measured receipt, workload and client/observer
identities. The measurement grant cannot authorize this call. The verifier checks
elapsed time, distinct arm and call identities, timely updates across the entire
deadline window and the delivered native observation. It checks original
manifests and retained wheel contents against source, storage observation IDs
across the group, the five-minute replay and thirty-minute integration budgets,
and report and cleanup times inside the stamped run. The tests simulate time
and authority only in isolated fixture directories. Nothing in these controls
records operational permission.

### Retained verifier and upstream run identity

For a new WIRE, TASKS or MEASURE input the driver prints one line of the form
`mcp-phase-run <phase> <nonce> <manifest_sha256>` after preflight. Preserve it in
the original verification log. The outer runner must stamp the same `nonce`
and `manifest_sha256` in its verification JSON. The eventual PROGRESS runner
uses the same format with the nonce in its run binding. This applies to new
upstream evidence only. Historical runner records retain their existing scope.

Keep the editable locked verifier environment and its original checkout with
the source and installation inputs. Intake checks the interpreter location,
editable origin, committed harness and lock and uses an offline, check-only
environment comparison. It recomputes WIRE fixture strings at the recorded
revision and checks the scenario inventory and resource caps. If the original
environment or manifests cannot be recovered, leave that decision open.
