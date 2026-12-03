---
phase_loop_plan_version: 1
phase: CLAIMS
roadmap: specs/phase-plans-v14.md
roadmap_sha256: 5ae4b86f30a2ada4c9051fb8717ea51334dc476b3449b3d483b95e5597d8a2d3
automation:
  suite_command: bash scripts/check_mcp_protocol_phase.sh CLAIMS
---

# CLAIMS: Record compatibility limits and reopening conditions

## Context

Draft for independent plan review against the signed R3 roadmap and the origin/main snapshot at the #177 landing. The byte-preserved decisions have SHA-256 `7572744f2aee0b8fa327dd69ad5dd6b437770e9688f49df343c45c4b3e18631f` and the Astra and Fable written attestations identify that digest. This plan grants no execution or operational authority.

After plan approval, a dated interim compatibility report and the D5 decision record can ship while MEASURE is open. The landed #173 record shows scoped, staged and summary cancellation and storage observations with independent readers/contenders. Its offline Claude Code collection skipped version probing. Native negotiation, token, timeout, visible status and full-operation duration remain unobserved. MEASURE owns its next observation and decision. Final acceptance joins TOOLS, TASKS and PROGRESS and requires either a verified measured decline for the exact pair or a verified adoption with delivered behavior and observed benefit on that pair. An open or missing disposition leaves final acceptance open.

## Interface Freeze Gates

- [ ] IF-0-WIRE-1 and IF-0-WIRE-2 — Consume #169 and the accepted WIRE intake record in the compatibility evaluation. Bind historical `wire.json` (`88f86014ee78a7df5439f7780a2a4482429d1fbce0f793b5cc84856b64540fa2`) and runner verification to their original manifest, accepted verifier and wheel. Distinguish installed July/November exchange, earlier handshake-model fixtures and synthetic peer fallback. Use the landed `--protocol-only` entrypoint and WIRE verifier/reporter contracts for the integrated replay.
- [ ] IF-0-TOOLS-1 and IF-0-TOOLS-2 — Consume #172, its full qualification and last repaired witness lineage, and the corresponding cumulative TASKS controls. Verify full projection and exact receipt identities, including the 373-row parity inventory and the repaired mixed-sample case index digest `c45e3a0d7ba2c9d6c763b195a983a643458c3f988e8360e4577d1be3a426e9ee`. Tie the original PMCP 3.0.3 before receipt (`f89cdd38f446f33938108596a688298e4ecc6f388635a370ec42176c12bb4106`), after-tools ordinary and archived comparison references to their original source, wheel and chronology, with the recorded owner timing amendment limited to its enumerated controls. Preserve earlier candidate/open entries as historical. Resolve exact landed-byte applicability from accepted evidence and tree provenance. A selected run, a pending historical note or an inferred acceptance from the merge alone cannot establish a final input.
- [ ] IF-0-TASKS-1 — Verify #175 runtime against the qualified head recorded in the reseal and verify Git tree equality. Bind #176 evidence to the reviewed head and shared tree identified in the owner entry. Resolve each landing from the named PR and verify it against the recorded provenance. Resolve the compatibility pointer to the #177 owner entry at 15:50:45 UTC on December 3, 2026. The entry grants full TASKS exit at the seven reviewed scopes and freezes 121 witness or disposition rows with 79 binding applicability requirements. Keep `admission`, `registry` and `pmcp_local` evidence-only. Recompute the owner-linked digests, verify the reseal links and compare the sealed bytes with #176. Treat pending/claims-ineligible fields in prior entries as dated scope, then apply the later owner disposition only to TASKS.
- [ ] IF-0-MEASURE-1 and IF-0-PROGRESS-1 — Admit the original storage and named-client receipts with their scope and disposition. For final intake, require the roadmap's measured disposition and the delivery evidence on adopt or scoped reason, reconsideration trigger and absence of product change on decline. Preserve the open evidence and its owner/next condition for interim reporting.
- [ ] IF-0-CLAIMS-1 — Freeze a metadata-only `compatibility.json` row contract linking each claim or gap to its exact upstream case/receipt and evidence tier, source/verifier identity, wheel or fixture runtime, client/revision/configuration, dated document row and verdict. The checker derives interim/final status from validated inputs and compares the published rows and decision text to the inventory. The effective suite returns nonzero while a final mandatory input is open.

## Lane Index & Dependencies

SL-0 — Evidence intake and integrated verification
  Depends on: (none)
  Blocks: SL-1
  Parallel-safe: no

SL-1 — Documentation sweep and compatibility decisions
  Depends on: SL-0
  Blocks: (none)
  Parallel-safe: no

## Lanes

### SL-0 — Evidence intake and integrated verification

- **Scope**: Reconcile accepted upstream observations and provide the integrated verifier and replay.
- **Owned files**: `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/test_mcp_protocol_receipts.py`
- **Interfaces provided**: verified receipt inventory, final reducer and conditional replay result
- **Interfaces consumed**: WIRE manifest and installed-wheel probe (pre-existing), full TOOLS and PMCP checkpoints (pre-existing), TASKS X2 and frozen index (pre-existing), MEASURE originals and conditional PROGRESS evidence (pre-existing)
- **Parallel-safe**: no
- test: Add deterministic controls for a wrong integrated wheel, a stale or swapped upstream digest, substituted case identity, forged owner approval, pending historical entry used as latest, misclassified fixture/PMCP evidence, inflated revision or platform scope and an open input counted as passing. Exercise adopt, decline and open with declared controls. Restore originals and verify equal positive projections.
- impl: Extend the existing driver and receipt CLI to accept CLAIMS and implement the signed `reconcile-integrated` contract. Validate retained originals against independent manifest expectations, reusing upstream verifiers and required cases. Keep historical checkpoint provenance distinct from the integrated candidate. Use fresh scratch and case reports for replay. Bind the projected compatibility rows to required observations and validate the SL-1 document rows against that projection. Make interim reconciliation available independently of the final reducer.
- verify: Run focused receipt controls and validate available originals before handing the row inventory to SL-1. Record unresolved references with affected row, reason, owner and condition. Final verification runs through the effective suite after SL-1 docs are ready.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-0.1 | test | (none) | `tests/test_mcp_protocol_receipts.py` | CLAIMS evidence falsifiers | focused receipt controls |
| SL-0.2 | impl | SL-0.1 | `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py` | (none) | driver syntax and read-only intake |
| SL-0.3 | verify | SL-0.2 | `tests/test_mcp_protocol_receipts.py` | CLAIMS reconciliation checks | focused receipt controls |

Verify the X2 index (`5937cd023229270ef977648e1f78c6330bf7ba8e06e8bbaad91a636e4d66e2de`), expiry receipt (`f180461121ec4d9197e79e5ec7881c6c3fe98cdba40f3a430c415ece7dbb1e56`) and 13:43:18Z reseal (`7775dadf928c48a8ddf0ad261fd0270064e7933b419f68d1d0c2068138585542`) against the owner entry and link the presidential decision digest as attributed there. Require its original bytes if independently validating that decision file. Follow the reseal's receipt hashes to the outcomes, replay and supplemental controls. Preserve 368 equal TOOLS rows and five approved November forbidden-mode changes. Keep hosted capture, offline reconstruction and local controlled-clock expiry distinct. The 999/1,000 ms boundary used a deterministic installed-wheel fixture with 1,000–5,000 ms bounds. The 60,000 ms shipped floor and clamp have registry evidence.

### SL-1 — Documentation sweep and compatibility decisions

- **Scope**: Publish dated rows, operator guidance and decision records derived from SL-0 intake.
- **Owned files**: `docs/SUPPORT_MATRIX.md`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md`, `docs/evaluations/mcpeval-prompt-pack.md`, `docs/validation/mcp-transport-decision.md`, `docs/validation/mcp-auth-boundary.md`, `docs/validation/ga-readiness-checklist.md`, `tests/docs/test_mcpbase_baseline_audit.py`, `tests/docs/test_mcpeval_surface_matrix.py`, `tests/docs/test_mcpeval_evidence_contract.py`, `tests/docs/test_mcpeval_prompt_pack.py`
- **Interfaces provided**: dated compatibility inventory, operator migration guidance, D5 record and docs closeout
- **Interfaces consumed**: verified receipt inventory, final reducer and conditional replay result
- **Parallel-safe**: no
- test: Check both audit dates and the current links, row provenance and explicit untested combinations, migration semantics, D5 reopening conditions and final-versus-interim status. Reject upgraded support claims and removed historical findings.
- impl: Publish one dated row per tested revision/client with package/version, launch path, fixture, capability, verdict and evidence kind. Label Claude-shaped metadata, actual named client, PMCP, Python ClientSession, raw legacy task, retained local wheel and delivered artifact individually. Preserve beta/controlled rollout and existing support tiers, dependency pins/caps, language, semantic and deployment boundaries. Date v8's original scope and link current claims. Apply the decision and operator boundaries below.
- verify: Run focused docs checks and read-only reconciliation for the interim report. When the final inputs are available, run the effective integrated suite and bind runner evidence to the verified document and receipt set.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-1.1 | test | SL-0.3 | `tests/docs/test_mcpbase_baseline_audit.py`, `tests/docs/test_mcpeval_surface_matrix.py`, `tests/docs/test_mcpeval_evidence_contract.py`, `tests/docs/test_mcpeval_prompt_pack.py` | dated evidence and decision boundaries | focused docs checks |
| SL-1.2 | impl | SL-1.1 | SL-1 owned docs | (none) | read-only reconciliation |
| SL-1.3 | verify | SL-1.2 | SL-1 owned docs and tests | interim and integrated claim audit | effective suite for final closeout |

**Operator boundaries.** Distinguish authenticated unknown-name `-32602`, unknown method and forbidden legacy augmentation `-32601`, text-only capacity and validation failures, and ordinary tool/domain results. Show migration for callers that parse `isError`, expect code 0 or retry timed-out mutations. Explain cancel-first versus completion-first, safe settled-result retrieval and process-local retention. Before retrying, inspect readiness, the selected generation and request-attributable committed counts after drain. Include tokenless timeout with a still-draining writer at its observed tier and fresh-process summary unavailability. Keep directory reindex and SQLite-locked summary dispatch-error parity with ordinary requests November-only. Preserve post-admission path-race and reindex zero-work retrieval gaps, configured-writer versus fresh-packaged summary reachability, packaged summary capacity gap and gateway-local dispositions. Preserve the zero-write stop, unreached chunks, repeated attempts and modeled roughly 33× pathological injected-provider cost without setting a new cost gate.

**D5 and independent work.** Record July Tasks as deferred. Reopen only when the product owner prioritizes a named deferred-retrieval workflow, an actual client declares the extension per request and accepts, polls and consumes the final result, and a supported SDK offers the integration or the owner accepts a bounded adapter estimate. Preserve the signed scope for a separately authorized reference-client exchange and bounded maintenance ownership. Record current synchronous behavior for undeclared and unsupported-declaration July callers. Keep the registry, SEP, dated schema, TS prerelease, Python SDK and client matrix statements tied to their separate artifacts. Describe the future extension wire contract and distinguish process-lifetime retrieval and expiry from restart recovery, including scoped persistence, retry, bounded retention, crash/restart and interrupted-writer proof before a stronger promise.

Use the signed HTTP/OAuth, sampling, subscription and legacy-retirement conditions in CLAIMS scope notes verbatim in substance. Require a named unmet remote/multi-principal need and the specified security design and evidence for HTTP. Preserve FastAPI admin/debug JWT and process-local STDIO auth. Keep legacy sampling under capability and commercial-egress checks, July free of server-originated sampling requests, subscriptions/list changes pending a named opt-in consumer, and other deferred surfaces pending specific demand. Require PMCP and other initialized-client usage/migration evidence and an owner-selected migration window for retirement. A broken PMCP boundary requires a verified fix or explicit compatibility decision to lift the affected rollout hold. Preserve cache policy and search warmup pending a separate measured owner decision.

Keep #107 sampler recovery, chunker 8 qualification and C8 under their existing independent gates and cutover decisions. A sampler restart cannot qualify task-handle recovery, and a prepared grammar cache cannot qualify offline first use, non-root behavior or v7 migration. Keep the November 10 v1.6.0 partial delivered acceptance, PMCP prepare/offline, unrun rehearsal/browser and deployed=false attribution. Release preparation, publication, deployment, pilot, live inference, production configuration, fleet qualification and support promotion require their existing separate authority.

## Verification

Planning intake validates the plan structure, signed roadmap digest, existing selector paths and effective-suite command discovery. The driver and receipt CLI at the planning base do not yet accept CLAIMS. SL-0 implements that branch. The command below is the final suite discovered from frontmatter, with private manifest/root and an absolute locked verifier interpreter.

```bash
bash scripts/check_mcp_protocol_phase.sh CLAIMS
```

Use the existing serial pytest wrapper with sanitized reports, explicit plugin loading, isolated scratch and required-case verification. Focused receipt controls use `tests/test_mcp_protocol_receipts.py`. Focused docs use the four SL-1 owned doc tests plus the landed `tests/docs/test_mcptasks_protocol_contract.py` and `tests/docs/test_mcp_measure_note.py` where checking inherited semantics. Integrated selectors include the affected deterministic WIRE, TOOLS, TASKS and MEASURE cases from the landed driver:

- Wire and SDK: `tests/test_mcp2_stdio_wire.py`, `tests/smoke/test_mcpeval_sdk_surface.py`, `tests/test_mcpauth_stdio_contract.py`.
- Tool results and effects: `tests/test_mcp_tool_output_matrix.py`, `tests/test_mcp_packaged_effects.py`, `tests/test_stdio_tool_descriptions.py`, `tests/test_tool_schema_handler_parity.py`, `tests/docs/test_mcpmeta_tool_metadata_contract.py`, `tests/docs/test_mcpstruct_call_tool_contract.py`.
- Tasks and storage: `tests/test_mcp_task_registry_settlement.py`, `tests/test_mcp_task_result_contract.py`, `tests/test_mcptasks_reindex.py`, `tests/test_mcptasks_write_summaries.py`, `tests/test_issue_145_serve_during_rebuild.py`.
- Cancellation, controls and docs: `tests/test_mcp_sync_cancellation.py`, `tests/test_mcp_client_progress_collector.py`, `tests/test_mcp_protocol_receipts.py`, and the focused docs selectors above.

Preserve per-phase manifest, collection and receipt contracts when grouping replay invocations. Reject missing required cases, deselection and unexpected skips or xfails. Preserve the normal 35% discovery floor. Replay installed dual-era behavior using `scripts/release_smoke.py --wheel --protocol-only` with the explicit verified wheel path/digest, install root and `--wire-receipt`. Validate source/lock, interpreter and SDK identity, import origin, effective caps and fixture/config identity. Reuse an identical installed digest/configuration where available. Any changed affected PMCP boundary requires original-kind scoped replay on final behavior with the actual PMCP client, and any changed adopted path requires original-kind named-client replay under the D4 budget. After-tasks uses `tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_after_tasks_checkpoint` when applicable. Adopt also consumes the delivered receipt and the PROGRESS-owned emitting wire race selection `tests/test_mcp_sync_progress.py` from the signed roadmap. Resolve its landed selector at final intake. Decline validates the exact measured pair and absence of a product change. An open decision causes final verification to fail while retaining validated interim evidence. Finish with `compatibility.json` and integrated `wire.json`, upstream receipt references, docs comparison and runner-stamped `verification.json` bound to effective-suite/log digests. Append only new original operational observations via `verification_evidence.append_evidence_entry(doc_path, entry)`.

## Execution Notes

The implementation lead owns evidence and the reducer. One integrator owns the driver and verifier edits. SL-1 owns the shared docs and tests. The product owner retains the decisions listed in the roadmap. Existing runtime, upstream evidence and frozen cases, dependency files, release records and generated package files are read-only in CLAIMS. No-doc-change decision for README, CHANGELOG and release notes. The signed phase updates the compatibility and decision records, and introduces no installation or release change.

Use the project admission procedure for heavy work and check available memory, swap, load, cores, pressure and effective cgroup limits before admission and again afterward. Use one heavy run per project/host, with private OS locking and cross-user coordination or authorized CI. Track owner, host, capped command, PID/job, private log and exit status. Run serial pytest, one build/install at a time, backend/probe managers capped at two workers/512 MiB, native pools capped at two and a 2 CPU/4 GiB process-tree ceiling. Verify effective caps and record usage. Stop admitting work at the ceiling and drain children before releasing admission. Follow the project interruption procedure without automatic retries.

Roadmap ceilings are 20 minutes per distinct wheel build/locked install, five minutes per short installed replay and 30 minutes per PMCP checkpoint. The historical three checkpoints are serial, up to 90 minutes plus wheel preparation. Plan at most baseline, TOOLS, TASKS and one integrated wheel. Declare any additional separately delivered PROGRESS wheel/replay in the manifest before starting. Reserve one integrated replay/check window up to 30 minutes plus scoped changed-boundary replay only within original limits. Preserve the separate shared 120-minute D4 allowance (15 setup, five cheap call, at most four serial 20-minute full arms, 20 drain/cleanup), zero default client and indexer spend and separate native authority. A ceiling overrun or missing authority leaves the affected observation open.

Use fresh owner-private 0700 run and wheel directories and write-once atomic 0600 observations. Reject stale files, traversal, symlinks and receipt overwrites. Bind schema, nonce, phase/EC, timestamp, source/verifier, lock and wheel, fixture/config, correlation identities, independent observation IDs, caps, counters, verdict and sanitized capture digest. Persist only allowlisted metadata. Keep raw wire/native output, source, arguments/results, provider payloads, paths to personal profiles and credentials out of logs and evidence.

## Spec Closeout Plan

- schema: `spec_delta_closeout.v1`
- decision: `canonical_spec_update`
- target surfaces: `docs/SUPPORT_MATRIX.md`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md`, `docs/evaluations/mcpeval-prompt-pack.md`, `docs/validation/mcp-transport-decision.md`, `docs/validation/mcp-auth-boundary.md`, `docs/validation/ga-readiness-checklist.md`
- evidence paths: `compatibility.json`, `wire.json`, referenced upstream phase receipts
- redaction posture: `metadata_only`
- downstream handling: `none`

Malformed evidence blocks closeout as `contract_bug`.

## Acceptance Criteria

- [ ] EC-CLAIMS-1 — Proven by `tests/docs/test_mcpbase_baseline_audit.py` and the effective suite's receipt-to-document comparison, falsified by a missing historical date, mismatched client/revision/evidence kind, omitted scope gap or misleading retry guidance.
- [ ] EC-CLAIMS-2 — Proven by `tests/docs/test_mcpeval_surface_matrix.py` for the D5 record, falsified by an omitted reopening prerequisite, an inferred actual exchange or an unearned restart promise.
- [ ] EC-CLAIMS-3 — Proven by `tests/docs/test_mcpeval_evidence_contract.py` and integrated `wire.json`, falsified by an unsupported July declaration changing the synchronous fallback, a changed rollout boundary or a broadened support claim.
- [ ] EC-CLAIMS-4 — Proven by `bash scripts/check_mcp_protocol_phase.sh CLAIMS`, falsified by a wrong integrated wheel, stale upstream digest, missing original-kind conditional replay, required case omission or any open mandatory input counted as passed.
