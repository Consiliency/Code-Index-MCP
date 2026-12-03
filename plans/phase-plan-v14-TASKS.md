---
phase_loop_plan_version: 1
phase: TASKS
roadmap: specs/phase-plans-v14.md
roadmap_sha256: 5ae4b86f30a2ada4c9051fb8717ea51334dc476b3449b3d483b95e5597d8a2d3
automation:
  suite_command: bash scripts/check_mcp_protocol_phase.sh TASKS
---

# TASKS: Settle legacy task outcomes safely

## Context

The merged V14 roadmap (#167) governs this plan. WIRE is landed. After accepted WIRE and independent approval of this plan, isolated TASKS fixture authoring may overlap TOOLS. SL-0 fixtures and new standalone SL-1/SL-2 fixtures may be authored provisionally in an isolated checkout. Require the accepted IF-0-TOOLS-1 matrix before adopting parity expectations and accepted IF-0-TOOLS-2 before affected shared dispatcher, wire, driver or reporter edits and cumulative PMCP replay. Closeout requires both accepted TOOLS gates. Pending #172 supplies provisional interfaces. Run 46974028483 records a failed admission after active cancel with no captured reply, readiness or settlement. Its cause is undetermined. Revalidate landed TOOLS before adopting its interfaces.

## Interface Freeze Gates

- [ ] IF-0-TOOLS-1 — Confirm accepted TOOLS and recheck the landed catalog-derived schema inventory, per-revision result conversion, error classification, capacity envelope and `tool-outcomes.json`. Reconcile fixture and case IDs with the landed matrix.
- [ ] IF-0-TOOLS-2 — Confirm the landed typed dispatch escape and both catches, auth/validation/setup ordering, manifest and CLI selectors, reporter and PMCP launch/config contracts. Admit the immutable original before and accepted after-tools references. Reconcile any changes before execution. Selected-suite output alone is insufficient.
- [ ] IF-0-TASKS-1 — Freeze one per-task transition and retrieval contract in `MCPTaskRegistry`: atomic cancel, separate worker owner and settled outcome, one finalization, pinned reader lifetime, independent public and settlement clocks. `TaskRuntime` receives the same process gate as `call_tool`. Freeze the typed settled tool-result or safe wire-error projection, canonical fence/checkpoint sequence, and required case IDs in the driver and receipt verifier. Use WIRE's phase/operation/mode/outcome IDs with revision, evidence kind and fixture keys.

## Lane Index & Dependencies

SL-0 — Registry transitions and retention
  Depends on: (none)
  Blocks: SL-1
  Parallel-safe: no

SL-1 — Runtime, writers and raw wire
  Depends on: SL-0
  Blocks: SL-2
  Parallel-safe: no

SL-2 — Qualification driver and consumer
  Depends on: SL-0, SL-1
  Blocks: SL-3
  Parallel-safe: no

SL-3 — Documentation sweep
  Depends on: SL-0, SL-1, SL-2
  Blocks: (none)
  Parallel-safe: no

## Lanes

### SL-0 — Registry transitions and retention
- **Scope**: Publish terminal state and retain settlement independently of cancellation.
- **Owned files**: `mcp_server/storage/mcp_task_registry.py`, `tests/test_mcp_task_registry_settlement.py`
- **Interfaces provided**: registry transitions and reader pins, scheduler controls
- **Interfaces consumed**: landed TOOLS capacity envelope (pre-existing), registry defaults and SDK task types (pre-existing)
- **Parallel-safe**: no
- test: Use a controlled clock and explicit worker, waiter-parked, waiter-woken and waiter-read barriers. Exercise cancel-first, completion-first (success and failure), repeated cancel, late progress and late settle, duplicate finalizer and stale owner. Observe both waiter orders (one first requests after cancel) and a separate no-waiter polling client.
- impl: Serialize state transitions under one synchronization discipline. Linearize cancellation flag, sticky public status, safe pending-drain message and public timestamp before reply. Publish a single immutable outcome and release worker ownership at safe exit. Atomically pin the result request before parking, recheck predicates on wake and unpin after copying the result for serialization, including cancelled readers. Keep the registry unlocked while parked or draining. Protect active records from expiry/deletion and eviction. Preserve negotiated creation-based wire TTL and createdAt. Start local expiry and retrieval floor at settlement, honor both the negotiated no-early-deletion window and local floor under eviction, and apply bounded capacity including retained records.
- verify: Run four independent controlled schedules. (1) Settle quickly with a long advertised TTL. After the shorter settlement-based retrieval floor elapses but before creation + advertised TTL, fill capacity, try eviction and explicit deletion, and require retention and refusal. At the wire deadline, prove pressure eviction and new admission. In a fresh matched record without pressure, check automatic expiry separately just before and at settlement + negotiated TTL. (2) Park reader R1 before cancel and R2 after the cancel reply. Hold the worker beyond the wire TTL, then settle and pause both readers after wake before copying. Advance beyond both settlement deadlines. Apply admission pressure, expiry and deletion with both pins held and again after only R1 copies. Require both to receive the identical immutable outcome and deletion/admission to succeed only after R2 copies. (3) Run an independent zero-reader drain across wire TTL, assert retention and refusal at settlement, then prove expiry and new admission with no retrieval. (4) Run a fresh polling-only arm across wire TTL: get status during drain with zero result readers, then issue the first result request after worker exit within the floor under pressure. Assert successful retrieval. In each arm preserve advertised ttl/createdAt and separately observe ownership, settled time, pin count and record lifetime. Replay a duplicate finalizer after another owner is admitted and verify its slot remains charged.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-0.1 | test | (none) | `tests/test_mcp_task_registry_settlement.py` | controlled schedules | focused SL-0 |
| SL-0.2 | impl | SL-0.1 | `mcp_server/storage/mcp_task_registry.py` | (none) | focused SL-0 |
| SL-0.3 | verify | SL-0.2 | `tests/test_mcp_task_registry_settlement.py` | reader and owner controls | focused SL-0 |

### SL-1 — Runtime, writers and raw wire
- **Scope**: Integrate the settled outcome with authenticated RPC dispatch and qualify the real writer boundaries.
- **Owned files**: `mcp_server/cli/task_runtime.py`, `mcp_server/cli/stdio_runner.py`, `mcp_server/cli/task_reindex.py`, `mcp_server/cli/task_write_summaries.py`, `tests/test_mcp2_stdio_wire.py`, `tests/test_mcpauth_stdio_contract.py`, `tests/test_mcptasks_reindex.py`, `tests/test_mcptasks_write_summaries.py`, `tests/test_mcp_task_result_contract.py`, `tests/fixtures/mcp/2025-11-25.schema.json`
- **Interfaces provided**: raw wire and writer observations
- **Interfaces consumed**: registry transitions and reader pins, landed TOOLS result matrix and dispatch escape (pre-existing), WIRE revision and package harness (pre-existing), writer fences (pre-existing)
- **Parallel-safe**: no
- test: Replace obsolete assertions for completed after cancel, error 0, metadata-only results and raw failure text. In the existing wire suite rewrite `test_task_retention_evicts_finished_tasks_and_refuses_when_all_run`, `test_running_tasks_never_expire_and_deleting_wakes_waiters` and `test_eviction_takes_older_finished_tasks_before_recent_ones` to enforce both clocks and pin eligibility. Active deletion leaves readers parked until worker settlement. Keep eligible oldest-first coverage with the clock past both deadlines. Use a duplex recorder keyed by request IDs, with bound waits and explicit path-entered acknowledgments. Qualify the schedules and boundaries below.
- impl: Route `TaskContext.complete/fail`, worker returns/finalizers and `TaskRuntime.run_task` outer failures through one owner settlement. Gate all four registered handlers before registry access. Extend the TOOLS typed dispatcher escape at both catches only for deliberate forbidden mode. Reuse the landed ordinary result projection for retrieval. Serialize checkpoint ownership for its full lifetime.
- verify: Run focused SL-1 and rebuild companion. Produce independent barrier and storage events for SL-2. Check real worker exit before publishing a settled result or returning admission.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-1.1 | test | (none) | SL-1 owned tests | wire/auth/real writers | focused SL-1 |
| SL-1.2 | impl | SL-1.1 | SL-1 owned runtime files | (none) | focused SL-1 |
| SL-1.3 | verify | SL-1.2 | SL-1 owned tests and read-only companions | ordered barriers and parity | focused SL-1 |

**Dispatch and retrieval.** Preserve SDK malformed-envelope validation. On task RPCs check revision, process gate, then registry. On November before auth and after a wrong secret require the identical correlated `-32600`, message `Handshake required`, data `{"code":"handshake_required"}` for all four methods. Count zero touches on preseeded known/unknown IDs and valid/invalid cursors. Cover empty/valid pagination, post-auth touches, fresh-process reset, disabled gate, public discovery/list and separate FastAPI JWT. After auth ensure unknown IDs on get/result/cancel, bad cursors and terminal/repeat cancel use `-32602`. Retain synchronous mutations, whole-repo legacy task domain refusal and text-only capacity retry. For each of the five forbidden ordinary tools require auth first and then mode rejection before handler/setup. For augmented handshake require `-32601` before secret verification, prove protected calls stay denied, then authorize with ordinary handshake. Preserve unknown-name TOOLS behavior and exercise unrelated exceptions with the same code.

Capture initialize, list, ordinary call and task methods for 2024-11-05, 2025-03-26, 2025-06-18 and 2025-11-25. The pinned methods map uses November models for all four. Report earlier exposure as project compatibility, compare actual keys and decode legacy JSON text/list wrapping per revision. In November only the two writers advertise optional task mode. July gets method-not-found before auth for all four task RPCs. Assert no task capabilities, execution or extension in July discovery/list, and obsolete augmentation retains ordinary synchronous behavior. Preserve the pinned SDK and middleware guard.

Use equivalent fresh ordinary/task fixtures and actual serialized retrieval. Validate listed schemas, JSON text, structured field presence, error flag, nullable file error and cancelled file merge note/counts, unpublished directory mutation flag and distinct zero-work persisted flags. Cover success, zero, partial commit, busy/rebuild, exception, and cancel followed by each refusal. Preserve the actual request's committed count and safe refusal through cancellation. A tool refusal produces an RPC result with `isError=true`. Merge related-task metadata with existing result metadata. Preserve safe protocol errors through the SDK error writer with the retrieval request ID. Interleave two same-tool tasks with distinct outcomes and conflicting presented metadata. Use `params.taskId` and compare original ordinary wire code/message/data exactly for objects, arrays, false, zero, string, absent and ordinary null serialization. Use the real authenticated forbidden-mode dispatch escape as the ordinary-path producer. In the declared fixture only, substitute static safe test ErrorData at that typed producer for an otherwise valid augmented call. Keep both existing catches and SDK dispatch/writer intact. Pair each original correlated tools/call error with the same fixture fault injected into the real task worker boundary and a distinct tasks/result request. Raise the typed fault from a worker seam after entry acknowledgement; only the designated safe type is projected into settled wire error. No production echo hook or generic MCPError passthrough. Verify SDK writer entry and raw original/retrieval frames before client normalization. SL-1 owns offline `tests/fixtures/mcp/2025-11-25.schema.json` from the modelcontextprotocol/modelcontextprotocol release tag `2025-11-25`, path `schema/2025-11-25/schema.json`, SHA-256 `1ffe4c5577974012f5fa02af14ea88df4b7146679df1abaaad497c8d9230ca8a`. Validate against its JSONRPCErrorResponse definition and pinned SDK 2.3.0 adapters, plus exact keys. Independently inject an unexpected sentinel-bearing exception from the worker and inspect the stored typed outcome and status before retrieval, raw client frames, decoded payloads and PMCP projection. Require the stable sanitized failure and sentinel absence at each boundary, with failed status unless cancel already won.

**Worker and storage barriers.** On normal context exit `TaskRuntime.running` joins its AnyIO group. Signal/EOF handling in `_serve` cancels the serve scope, requests index-manager stop and arms a three-second forced-exit watchdog. Reindex uses shielded `run_sync` with `abandon_on_cancel=False`. Preserve safe drain and cover scoped EOF/signal under controlled release within grace, normal exit and cleanup after worker/fence exit. Treat forced exit as interrupted evidence. Verify writer-active → cancel reply/get → reader/admission probe → write release → worker-exit → result and reacquisition. Run completion-first success/failure and cancel-first late success/failure, compare terminal notifications to subsequent get and correlate distinct public and settlement timestamps. Record progress advancing through the actual operation and use a matched uncancelled control.

Use two independent schedules with real RepoResolver and distinct directory scopes in a disposable registered repository. In the cancellation arm start at ready G0, hold A after its real progress save. Have an independent reader capture the presence and bytes of both .reindex-state and .reindex-state.tmp, including A’s distinctive remaining and last-completed paths. Start B and wait for acknowledgement that it has attempted the canonical lock. While A still holds the lock and before cancelling it, repeat both reads and require identical presence and bytes. Cancel A and release it into the cancellation check. Record the failed stage, selected generation and actual readiness from a fresh registry reader, and B’s correlated result, including any refusal before staging. Check that A’s unpublished marker is absent. This arm establishes the cancellation outcome even when B cannot enter its writer.

In the delayed-finalizer arm start from a fresh ready registration. Let A publish G1, delay its outer async finalizer, independently observe G1 and resolve B against G1. Require B to enter the real staged mutation and pause after its real progress save. Bracket A’s outer finalizer with independent reads of both checkpoint files; verify B’s distinctive remaining and last-completed paths, presence and bytes survive. Release B, require publication of G2, and verify the selected generation and B’s marker with a fresh registry/store reader. Keep initial, progress and final checkpoint saves/clears within the mutation worker’s canonical reentrant lock through publication or failure. Observe A’s last checkpoint operation before B acquires the lock; record worker settlement separately.

For summaries the provider yields outside the fence. Hold at a real provider/inter-batch barrier for wire ordering and a threaded or process barrier for contention inside the synchronous batch fence. Keep transaction atomicity and preserve prior commits. Use separate fresh readers after commits and after drain. Attribute preexisting rows, earlier request batch, target batch and competing writer rows with distinguishable chunk/profile/prompt and batch markers, including another writer filling identical keys. Observe zero/positive counts, all-or-none target rows, before-cancel and during-drain commits, busy/rebuild after cancel and late failure. For both writers use a separate process on the canonical registered path through `IndexingLockRegistry.acquire` to prove contention while the real fence is held and reacquisition after release. Also prove acquisition while a summary provider is parked. Keep wire waits off a synchronously blocked event loop. Record publication and data visibility as distinct events. Use disposable repositories and real handlers/stores with declared deterministic provider and resolver/store injections where packaged wiring refuses.

### SL-2 — Qualification driver and consumer
- **Scope**: Produce and independently verify fresh storage, race and installed PMCP evidence.
- **Owned files**: `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/mcp_protocol_case_report.py`, `tests/test_mcp_protocol_receipts.py`, `tests/smoke/test_mcp_pmcp_consumer.py`, `tests/test_mcp_tool_output_matrix.py`, `tests/test_mcp_packaged_effects.py`
- **Interfaces provided**: TASKS driver, verified receipts and consumer verdict
- **Interfaces consumed**: landed WIRE/TOOLS harness and historical receipts (pre-existing), scheduler controls, raw wire and writer observations
- **Parallel-safe**: no
- test: In separate scratch roots falsify missing polling-only evidence, early slot release, mismatched checkpoint ownership, overwritten terminal state, scalar reshaping, attribution without an independent observer, absent replay, forged links, leakage and wrong child caps.
- impl: Add TASKS preflight/projection/verification and serial driver selectors. Preserve WIRE/TOOLS paths and other landed cases. Project actual fixture observation events with distinct writer/reader/contender IDs into versioned receipts. Bind case IDs to checked-in requirements and independently supplied manifest. Keep verifier read-only and fail on missing, skipped, stale or mismatched data. Add a focused control selector and a one-shot operational replay path.
- verify: Consume original historical before by digest and run/manifest identity, along with accepted after-tools for its own wheel. Preserve the original before's timing and coverage. Treat the exact-baseline task supplement as retrospective and link it separately, likewise any newly collected comparator. Missing historical coverage remains explicit and cannot be backdated. Use matched gateway/dependencies, auth/fixture inputs and paired raw requests. Record before/after-tools observations for their own backends. Require any missing mandatory upstream evidence to be resolved through the TOOLS gate or runner-stamped roadmap amendment before relying on it.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-2.1 | test | (none) | `tests/test_mcp_protocol_receipts.py` | evidence falsifiers | focused SL-2 |
| SL-2.2 | impl | SL-2.1 | remaining SL-2 owned files | PMCP replay | focused SL-2 |
| SL-2.3 | verify | SL-2.2 | SL-2 owned files | fresh admitted driver run | effective suite |

Run 46974606330 adds linked retrospective supplements on both pinned wheels. At relay cancel ingress the request was observable, but the worker completed before backend forwarding. The backend returned code 0 and the completed result remained retrievable. That ordering does not prove active backend cancellation. In the capacity control, 256 reindex admissions preceded a forwarded text-only refusal with `isError=true`, wrapper `ok=true` and retry guidance, with no created task. Packaged stateless `write_summaries` refused before task admission even with the registry full. Reproduce capacity with reindex and qualify summary settlement separately with the declared injected writer. For after-tasks hold the worker until backend cancel processing and reply are witnessed, then release. In the completion-first arm require backend forwarding after observed completion where the API permits it, and pair any local terminal denial with direct correlated proof.

In the active-cancel after-tasks arm, keep one real installed PMCP session, one backend process, one registered repository and occupancy below capacity throughout. Hold the first valid scoped reindex inside its real writer, correlate forwarded admission and cancel with their backend replies, and observe public cancellation before release. Release and observe worker/fence exit and immutable settlement. Then invoke a second valid scoped reindex via that same session on a different fixture path, using the currently published ready generation. Require a distinct task ID, forwarded admission and successful retrieval via that ID with the second path's result. Record first and second request/reply correlations, settlement/occupancy, and independent readiness and generation before the second admission and at failure if it fails. Capture whether the second call forwarded, its sanitized backend/client replies or the observed missing-reply deadline. Keep the capacity run separate. Run 46974028483 remains undiagnosed regardless of the new result.

On the retained TASKS wheel, exercise actual PMCP catalog/describe/invoke/task wrappers on isolated open and secret-enabled sessions. Use a forwarded success control on each run and filtered backend ingress/egress. Exercise unknown tool/method, invalid args, pre-auth/wrong-secret task calls, ordinary auth recovery, all forbidden modes, active cancellation, both race orders, terminal/unknown cancels, cursor/ID faults, capacity and successful, cancelled, failed and protocol-error retrieval. Label attempted zero-forward local denials and unexposed operations separately, with independent raw backend proof. PMCP can handle terminal or untracked cancel locally. Confirm forwarded changes, client-visible usable status/outcome and stable TOOLS behavior. Installed replay asserts package identity and real reachable paths. A summary wiring refusal and a real-store injected fixture have separate verdicts. Hold landing/rollout for a consumer break pending verified fix or owner compatibility decision.

**Installed matrix reuse.** In the inspected pending TOOLS code, both matrix files gate installed cases on `MCP_PROTOCOL_PHASE=TOOLS`, and the TOOLS driver binds that phase to `after-tools` and collects the PMCP smoke. SL-2 alone owns the matrix guard/reporting changes. Admit `TASKS` with invocation `installed-tools-matrix` in those files and their producer branches, preserving the accepted TOOLS path. Expand the TASKS reporter with a dedicated invocation check and manifest binding. Use a private TASKS manifest binding the retained after-tasks wheel, verified entrypoint/install descriptor, fixture, nonce, verifier and collection contract. After preflight and scratch setup use the focused options below.

```bash
env -u MCP_TOOLS_RUN_MANIFEST \
  MCP_PROTOCOL_PHASE=TASKS MCP_PROTOCOL_CHECKPOINT=after-tasks \
  MCP_PROTOCOL_PYTEST_INVOCATION=installed-tools-matrix \
  MCP_PROTOCOL_RUN_MANIFEST="${MCP_TASKS_RUN_MANIFEST:?}" \
  MCP_PROTOCOL_INSTALL_ROOT="${MCP_PROTOCOL_INSTALL_ROOT:?}" \
  MCP_PROTOCOL_EVIDENCE_ROOT="${MCP_TASKS_EVIDENCE_ROOT:?}" \
  "${focused[@]}" -p tests.mcp_protocol_case_report \
  tests/test_mcp_tool_output_matrix.py tests/test_mcp_packaged_effects.py
```

Partition the accepted TOOLS required nodes and witnesses for these two files into this invocation. Bind the exact expected case/variant set independently, require every installed node and witness to pass, and reject missing, skipped, deselected, duplicate, wrong-wheel or wrong-checkpoint cases. Exercise missing and skipped cases against the real verifier. Run other TOOLS companions through the focused suites. Collect PMCP separately. Read the accepted after-tools receipt in place.

### SL-3 — Documentation sweep
- **Scope**: Record observed legacy behavior and support limits.
- **Owned files**: `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/SUPPORT_MATRIX.md`
- **Interfaces provided**: dated compatibility and support conclusions linked to verified evidence
- **Interfaces consumed**: scheduler controls, raw wire and writer observations, verified receipts and consumer verdict
- **Parallel-safe**: no
- test: Reconcile each claim with exact revision, observed fields, launch kind, case and receipt identity.
- impl: Update only TASKS-related sections. Record earlier revisions as compatibility, July exclusion, bounded process-local retention, packaged/fixture limits, gateway-local versus forwarded observations, and open combinations.
- verify: Run focused SL-3 and inspect doc claims against accepted receipts.

No-doc-change decision for README, CHANGELOG and release notes. The phase documents observed compatibility and support in the two owned surfaces and does not change installation guidance or cut a release.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-3.1 | test | (none) | SL-3 owned docs | receipt-to-claim review | focused SL-3 |
| SL-3.2 | impl | SL-3.1 | SL-3 owned docs | (none) | focused SL-3 |
| SL-3.3 | verify | SL-3.2 | SL-3 owned docs | compatibility regressions | focused SL-3 |

## Verification

From the verifier checkout, discover the installed harness with `command -v phase-loop`, `phase-loop --version` and `phase-loop --help`. Resolve the installed Codex bundle with `phase_loop_runtime.skill_paths.resolve_skill_bundle_root("codex")` using the launcher interpreter. Use its `codex-plan-phase/scripts/validate_plan_doc.py`, dispatch-hint validation and the installed execute skill's IF-0-VC-2 command checks. Discover the pinned SDK methods map from the manifest's interpreter and inspect the installed PMCP `pmcp/tools/handlers.py` and `pmcp/client/manager.py` using the gateway interpreter. Confirm the actual November schema fixture, adapter and env/selectors after TOOLS lands.

Future focused commands use the provisioned locked interpreter, with no ambient pytest options or source injection. New selectors become runnable after their owning lane writes them. Run smoke only through the admitted driver with private manifest and output root. Bootstrap with `uv sync --locked --extra dev`. Preserve the normal coverage gate.

```bash
export MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
export PYTEST_ADDOPTS= PYTEST_PLUGINS= PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
focused=("${MCP_PROTOCOL_VERIFIER_PYTHON:?}" -m pytest -c pytest.ini --confcutdir=tests
  -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no
  -p no:xdist -p no:cacheprovider -p pytest_cov.plugin -p pytest_asyncio.plugin -p pytest_timeout -q)
"${focused[@]}" tests/test_mcp_task_registry_settlement.py
"${focused[@]}" tests/test_mcp2_stdio_wire.py tests/test_mcpauth_stdio_contract.py \
  tests/test_mcptasks_reindex.py tests/test_mcptasks_write_summaries.py \
  tests/test_mcp_task_result_contract.py tests/test_issue_145_serve_during_rebuild.py
bash -n scripts/check_mcp_protocol_phase.sh
"${focused[@]}" tests/test_mcp_protocol_receipts.py
"${focused[@]}" tests/docs/test_mcptasks_protocol_contract.py tests/docs/test_mcpeval_surface_matrix.py \
  tests/docs/test_mcpeval_evidence_contract.py
bash scripts/check_mcp_protocol_phase.sh TASKS
```

The effective suite validates prerequisite references, runs the focused companions and installed matrix invocation, collects the cumulative PMCP checkpoint once, and verifies all projections. Bind `verification.json` to the effective suite/log digest. Attach fresh operational originals using runner `verification_evidence.append_evidence_entry(doc_path, entry)`; preserve original evidence kind on amendment. Missing real evidence fails the gate.

## Execution Notes

SL-1 owns runner integration and task-specific wire changes. SL-2 owns shared driver, validator, reporter and installed matrix guard changes. Reconcile MEASURE and any intervening landings with those single writers before applying shared edits. Keep existing lock, checkpoint, handshake, resolver and rebuild regression companions read-only, including `tests/test_repo_resolver.py`. Keep dependency and generated files, release/installation guidance and July progress outside the implementation. Amend ownership before expanding the touch set.

Use a fresh 0700 root, private retained install and exclusive atomic 0600 receipts. Reject traversal, symlinks and reused roots. Provision one locked wheel per distinct source using landed WIRE helpers. Verify isolated outside-checkout import/executable, wheel and lock digests, Python ≥3.14 and both MCP distributions at 2.3.0. Bind nonce, source, verifier, gateway, fixture/config and revision, case/EC, kind, elapsed time, ordered normalized correlations, independent observer IDs and effective child caps. Filter in memory at collection across stdout/stderr, pytest and gateway streams. Persist typed checks, counters and sanitized digests. Exclude raw frames, secrets, free text, commands/env dumps, private paths, source, prompts and provider data. Check sentinel absence before publication.

Follow AGENTS.md headroom thresholds and checked cgroup pressure/usage, then recheck after heavy admission. Use one tracked heavy run per project, private OS lock plus documented cross-user admission or authorized CI. Keep local pytest serial, cap manager at two workers/512 MiB in effective children and native pools at two. Bound the full tree to 2 CPUs/4 GiB, record effective caps and peak RSS. Track owner, host, command, PID/job, private log and process-tree exit. Allow 20 minutes per distinct wheel/install, five per short installed replay and 30 per PMCP checkpoint including drain. Reuse admitted historical receipts and identical wheels. Flag single-node proof cost over about five minutes. On interruption preserve partial evidence and investigate before a deliberate bounded retry under AGENTS.md. Missing admission keeps the affected evidence open.

## Spec Closeout Plan

- schema: spec_delta_closeout.v1
- decision: canonical_spec_update
- target surfaces: `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/SUPPORT_MATRIX.md`
- evidence paths: `task-races.json`, `legacy-storage.json`, `pmcp-after-tasks.json`
- redaction posture: metadata_only
- downstream handling: CLAIMS consumes frozen IF-0-TASKS-1 and the verified TASKS receipts, including consumer verdict and any open rows, for integrated reconciliation

Receipt paths are relative to the private root. Malformed evidence blocks closeout as `contract_bug`.

## Acceptance Criteria

- [ ] EC-TASKS-1 — proven by `bash scripts/check_mcp_protocol_phase.sh TASKS`, falsified by cancel reply before terminal publication or late transition overwriting the winner.
- [ ] EC-TASKS-2 — proven by `bash scripts/check_mcp_protocol_phase.sh TASKS`, falsified by early capacity/fence release, lost parked reader or failed first polling retrieval after TTL-crossing drain.
- [ ] EC-TASKS-3 — proven by `bash scripts/check_mcp_protocol_phase.sh TASKS`, falsified by parity divergence or unobserved commit attribution.
- [ ] EC-TASKS-4 — proven by `bash scripts/check_mcp_protocol_phase.sh TASKS`, falsified by secret verification on forbidden augmentation or an escaped capacity fault.
- [ ] EC-TASKS-5 — proven by `bash scripts/check_mcp_protocol_phase.sh TASKS`, falsified by denied registry access or auth preceding July method exclusion.
- [ ] EC-TASKS-6 — proven by `bash scripts/check_mcp_protocol_phase.sh TASKS`, falsified by metadata-only retrieval, wrong RPC correlation or reshaped error data.
- [ ] EC-TASKS-7 — proven by `bash scripts/check_mcp_protocol_phase.sh TASKS`, falsified by a waiting writer replacing the owner's checkpoint or a stale finalizer clearing a newer checkpoint.

### 2026-12-03 ruling follow-up and shared-file ownership

The first December 3 TASKS ruling authorizes a repair within the existing lane ownership.
SL-1 records the dispatcher integration and writer boundary in
`mcp_server/cli/tool_handlers.py`, `mcp_server/cli/task_write_summaries.py`
and `mcp_server/cli/task_reindex.py`, with the TASKS reindex and summary regression
fixtures. SL-2 owns the TASKS-only receipt predicates and PMCP fixture in the
shared `scripts/protocol_receipts.py`, `tests/test_mcp_protocol_receipts.py`
and `tests/smoke/test_mcp_pmcp_consumer.py`. This records the shared-file
responsibilities for the repair and preserves the prior phases' ownership,
admission, evidence, and support boundaries.

The December 3 TASKS recheck ruling preserves the upstream November JSON
Schema pin in SL-1 as an exception to the plan linter's
`mutable_tracked_blob_pin` finding. The vendored bytes match the upstream
release asset and the digest already required by the reviewed plan. The
exception applies to that fixture only. The raw linter still reports the
finding and the plan's word-budget warning.
