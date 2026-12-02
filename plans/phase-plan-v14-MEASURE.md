---
phase_loop_plan_version: 1
phase: MEASURE
roadmap: specs/phase-plans-v14.md
roadmap_sha256: 5ae4b86f30a2ada4c9051fb8717ea51334dc476b3449b3d483b95e5597d8a2d3
automation:
  suite_command: bash scripts/check_mcp_protocol_phase.sh MEASURE
---

# MEASURE: Observe July cancellation and measure client benefit

## Context

The merged V14 roadmap governs acceptance. Planning baseline is origin/main at c707cee. PR #169 implementation 4588a63 and its documentation-only branch update a32668c are provisional WIRE interface references. WIRE is the sole phase prerequisite. TOOLS and TASKS may proceed independently, with serialized integration for shared files. PROGRESS consumes the measured disposition. CLAIMS may report interim observations while MEASURE remains open.

## Interface Freeze Gates

- [ ] IF-0-WIRE-1 — Confirm the landed WIRE code and accepted wire receipt before execution. Reconcile installed executable/import origin, matching retained wheel bytes, Python ≥3.14, locked MCP and MCP Types 2.3.0, and July exchange evidence. Build and retain once per distinct admitted runtime using landed WIRE provisioning; validate each install against its own clean source and lock.
- [ ] IF-0-WIRE-2 — At landing compare `mcp_protocol_run.v1`, `mcp_protocol_wire.v1`, required scenario/identity fields, `MCP_PROTOCOL_VERIFIER_PYTHON`, reporter selectors and `preflight`, `verify`, `audit`, `clean-pytest` command contracts. PR #169 currently selects WIRE only. Reconcile any drift and review changes before implementation. Preserve prior selectors and protect shared driver, validator, reporter and documentation edits through one integrator; rebase/reconcile any intervening phase landing before qualification.
- [ ] IF-0-MEASURE-1 — Freeze the MEASURE manifest section, required cases below and versioned `july-storage.json` and `client-progress.json` projections. Bind cancellation and storage by operation, fixture, request and independently attributable reader/contender observations. Bind the native client and comparison arms to one admitted pair and exact runtime and fixture identities. Expose `require-observation client-progress.json` and a read-only `decision` contract returning exactly `adopt`, `decline` or `open` on valid evidence. PROGRESS owns the delivered-stage implementation and delivery receipt; measurements and synthetic emission remain separately labeled.

## Lane Index & Dependencies

SL-0 — Evidence and driver contract
  Depends on: (none)
  Blocks: SL-1, SL-2, SL-3
  Parallel-safe: no

SL-1 — Unconditional July wire and storage observations
  Depends on: SL-0
  Blocks: SL-2, SL-3
  Parallel-safe: no

SL-2 — Named-client collection
  Depends on: SL-0, SL-1
  Blocks: SL-3
  Parallel-safe: no

SL-3 — Compatibility docs sweep
  Depends on: SL-0, SL-1, SL-2
  Blocks: (none)
  Parallel-safe: no

## Lanes

### SL-0 — Evidence and driver contract
- **Scope**: Extend the landed WIRE verifier with the MEASURE manifest, receipt predicates and serial selection.
- **Owned files**: `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/mcp_protocol_case_report.py`, `tests/test_mcp_protocol_receipts.py`
- **Interfaces provided**: MEASURE receipt contract
- **Interfaces consumed**: IF-0-WIRE-1 (pre-existing), IF-0-WIRE-2 (pre-existing)
- **Parallel-safe**: no
- test: Admit controls for each real case ID and reject missing/empty/skipped cases, cancel without active writer, conflicting generation/lock attribution, absent client/version/token observation/duration/deadline, forged token or observation links, mismatched arms, adoption without observed benefit, unsupported decline, open verdict, mislabeled injected results, stale/wrong-wheel identity, wrong caps, unsafe or reused paths and leaked sentinels in keys or values. Validator fixtures use isolated roots and cannot close the operational gate.
- impl: Keep WIRE environment isolation, sanitized case reporting, private scratch cleanup and output audit. Provide a focused `--collect-measure-storage` driver mode that runs only the cancellation selectors and exclusively publishes the original storage receipt. Keep focused collection and receipt controls independent of client availability. Require both original receipts and their observation linkage for phase success. Bind focused collection and integrated verification to one fresh private run root and nonce. Give each collection step its own exclusive output and the integrated suite its own one-use marker and scratch reports. Keep originals read-only during verification. Reject stale, unrelated or already verified roots. Audit both success and failure, including missing client evidence, after recording unconditional results. Verify projected receipts against independent expected manifest inputs, types, IDs, ordered relations and bounded case counters. Use fixed diagnostic codes. Include positive zero/partial/fully committed and before/after-publication controls. Reject swapped staged/selected reads, missing cancel/drain samples, publication inferred from a SQLite commit, a fabricated contender, a same-process lock probe, a no-op summary control, and preexisting rows credited to the request.
- verify: Use the focused receipt controls and driver syntax check below.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-0.1 | test | (none) | `tests/test_mcp_protocol_receipts.py` | MEASURE positive/negative controls | focused receipt check |
| SL-0.2 | impl | SL-0.1 | `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/mcp_protocol_case_report.py` | (none) | driver syntax check |
| SL-0.3 | verify | SL-0.2 | `tests/test_mcp_protocol_receipts.py` | phase isolation and receipt controls | focused receipt check |

### SL-1 — Unconditional July wire and storage observations
- **Scope**: Prove request silence and actual persisted outcomes through real writer settlement with a full-duplex recorder.
- **Owned files**: `tests/test_mcp_sync_cancellation.py`
- **Interfaces provided**: July storage and wire observations, real worker-boundary control
- **Interfaces consumed**: WIRE runtime (pre-existing), MEASURE receipt contract
- **Parallel-safe**: no
- test: Require `test_july_cancel_session`, `test_scoped_reindex_cancellation`, `test_staged_reindex_cancellation`, and `test_summary_batch_cancellation`, with independently selected timing cases below.
- impl: Drive the production dispatch and writer paths with synchronization seams around actual work. Record installed replays separately from instrumented real-writer fixtures. Use disposable registered default-branch stores, isolated homes and fixture permissions. Exercise the installed July entrypoint and record packaged summary reachability separately; if it refuses, label that outcome and explicitly inject resolved context, real SQLite store, writer and permitted deterministic local provider for the summary race. Preserve the actual generation and batch fences. Never seed the expected writer outcome or replace dispatch with a canned reply.
- verify: Run focused storage collection in the fresh phase root regardless of client availability or decision. Retain the validated storage original for the SL-3 note and integrated verification.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-1.1 | test | (none) | `tests/test_mcp_sync_cancellation.py` | barrier, wire and independent storage controls | focused cancellation check |
| SL-1.2 | impl | SL-1.1 | `tests/test_mcp_sync_cancellation.py` | real writer orchestration and projection | focused cancellation check |
| SL-1.3 | verify | SL-1.2 | `tests/test_mcp_sync_cancellation.py` | all unconditional cases | focused cancellation check |

Establish an active writer barrier, send inbound cancellation by request ID with a distinct token, and observe cancel processing before releasing the barrier. Retain all frames in memory through worker exit, a successful later call and process drain. Cover concurrent unrelated calls, unknown cancel ID and late cancel after observed completion. Preserve the original response and unrelated traffic. Report baseline token suppression as unexercised when no synchronous emission occurs.

| Required timing cases | Independent storage and process controls |
|---|---|
| Scoped reindex before first commit and after committed staged work | Use a nested path with multiple changed fixture files to exercise `run_repository_mutation → RepoResolver.mutate → _rebuild_repository_index_locked(stage_operation=…)`. Pause inside the first real file transaction before commit and, in a separate case, after one file commits in the stage while later work is pending. Read the stage and the registry-selected generation separately. Attribute any later publication to the real registry swap. |
| Registered whole-repo reindex before and after publication | Follow `GitAwareIndexManager.rebuild_repository_index`. Pause inside the first real file transaction, after nonempty staged commits at `_rebuild_checkpoint("before_publish")`, and in a separate case just after the delegated `RepositoryRegistry.publish_generation` returns, before writer exit. Read the previously served generation where readiness permits and witness the new selection after the swap. |
| Summaries with provider await pending and provider returned before fence | Drive `ComprehensiveChunkWriter.process_scope → summarize_file_chunks` with a gated deterministic provider. Use a test-only async wrapper around `_await_summary_call_with_timeout` with an explicit timeout so the real provider await resolves with nonempty results before the wrapper yields at the pre-fence barrier. Cancel via the recording session and witness processing at each barrier. Wrap/delegate the actual `RepoResolver.write_fence(ctx)` and hold inside its allowed transaction for independent contention. |

For both reindex scopes, capture baseline, cancel (after ingress and before barrier release), and drain (after worker settlement) with fresh read-only SQLite connections and independent registry lookups. Record stage identity/path label, marker counts/digests for committed stage rows, and separately the selected registration/generation and its queryable marker or typed readiness. After drain re-open the stage if retained, or independently record its removal or promotion (same stage identity now selected) and query the selected store. Record actual commits and swaps during drain. Assert the pre-commit versus committed-stage cases and both sides of publication with matched uncancelled controls. A staged SQLite commit and a registry publish are two independently observed events.

In summary cases, use multiple chunks per batch and at least two eligible batches in the same request for the prior-commit control. Fresh reads must attribute three disjoint sets by chunk hash/profile/prompt and request-correlated batch IDs: preexisting fixture summaries, the earlier batch committed by this invocation, and the target batch. Require all-or-none target rows at cancel and drain, earlier-batch retention, and a matched uncancelled run that commits the nonempty target batch via the same transaction. While the provider waits, a separate process must acquire and release the registered repository lock; during the real allowed batch fence its bounded attempt must fail and then reacquire after release. Allow the main loop to process cancellation at yielding barriers. Use a thread/process barrier inside the synchronous fence for the contention control.

For each mutation use a separate process contending through `IndexingLockRegistry.acquire(repo_id, repo_path=<canonical registered workspace root>)` while the real writer holds the lock. The current fixtures use a second contender after release and establish exclusion and later availability. Same-process reacquisition remains a separate acceptance obligation. Record ordered events and fresh reader/contender identities. Describe observed drain behavior. If the landed candidate supports cooperative stop, prove its zero/partial-commit and before/after-publish boundary independently. Unexpected production defects require scoped amendment before runtime edits.

### SL-2 — Named-client collection
- **Scope**: Collect native client feasibility, full-reindex timing and the bounded comparison when required.
- **Owned files**: `scripts/collect_mcp_client_progress.py`, `scripts/mcp_client_measurement_server.py`, `tests/test_mcp_client_progress_collector.py`
- **Interfaces provided**: named-client observations or open record
- **Interfaces consumed**: MEASURE receipt contract, real worker-boundary control
- **Parallel-safe**: no
- test: Use offline doubles to reject unsupported token substitution, arm mismatch, missing native events, deadline/duration confusion, legacy-only preflight, and adapter leakage. Label doubles as mechanics controls. Exercise emitting lifetime guards on a real writer before the adapter can supply benefit evidence.
- impl: Resolve approved client executable, version-specific argv and explicit fixture-only MCP config from private manifest. Prefer actual installed Claude Code negotiating July. Run it from a disposable project with isolated profile and explicit server configuration. Disable ambient server loading and discovery of the reference clone’s tracked `.mcp.json` and its `op` command. The clone is solely the indexing target. Before any full run require the named installed client to complete July discovery (`tools/list`) and a successful ordinary July `tools/call` (fixture `get_status`, after confirming exposure in discovery). Observe the selected revision and negotiated envelope in the duplex recorder. Independently demonstrate access to native status and timeout settings/events for that client. The cheap request supplies feasibility evidence only. Record unavailable or legacy-only promptly. Collect outside suite replay, using a fresh private root and runner-stamped original observations where native evidence needs the operator.
- verify: Run focused collector fixture controls and the authorized collector once. Validate its original with a focused read-only check that accepts a well-formed `open` record with reason, owner and next condition, and rejects missing or inconsistent evidence. A valid open collection can reach SL-3. The integrated suite alone applies the phase acceptance predicate.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-2.1 | test | (none) | `tests/test_mcp_client_progress_collector.py` | collector and adapter controls | focused collector check |
| SL-2.2 | impl | SL-2.1 | `scripts/collect_mcp_client_progress.py`, `scripts/mcp_client_measurement_server.py` | (none) | authorized collector command below |
| SL-2.3 | verify | SL-2.2 | `tests/test_mcp_client_progress_collector.py` | collector/adapter verification | focused collector check and read-only original check |

Use one clean disposable Consiliency/Code-Index-MCP clone on the registered default branch at the roadmap’s inspected revision. Record repository identity, revision and size, registry and initial generation, whole-repository `reindex(repository=<registered name>)`, offline lexical configuration and locked parser stack. Restore equivalent starting state for each arm. Correlate native events and bidirectional wire observations with the full call's actual July metadata and token presence/type, independent of the cheap call. Record default/effective timeout and settings, observed deadline/reset, native visible status, completed writer duration and fresh-reader completion. After client timeout observe settlement or use a matched completion control. Keep native deadline and measured writer time separate.

The collector owns a private measurement-only launcher, `scripts/mcp_client_measurement_server.py`, which imports the admitted installed runtime and delegates to its real July dispatch and writer. Wrap the synchronous July reindex handler to bind a request-lifetime key (session, request ID and exact typed token in memory) and carry it into the actual staged worker. Wrap/delegate `_rebuild_repository_index_locked` and count eligible `EnhancedDispatcher._index_file_with_lexical_timeout` returns with indexed status in its staging context, deduplicating file work and recording actual stage identity and terminal writer result; observe registry publication separately. Verify the landed call chain and propagated key in focused controls before attempting the named client. Both suppressed and emitting arms use that same instrumentation, fixture and work counter. Suppressed routes no notifications; emitting sends on the session loop only after per-request lifetime checks. Record observer events and fresh registry-selected completion independently of wire progress and native status. Label this runtime instrumented and record launcher digest plus wheel/import provenance. If correlation, counted staged work, settlement or necessary native status/deadline evidence is unobservable, record `open` with the specific gap. Keep worker callbacks and notifications out of the production package.

When the client issues a token or the operation exceeds its effective timeout, run the roadmap’s bounded feasibility/outcome probe. Use the baseline as the suppressed arm when matched. With a usable token, enable the local measurement-only adapter at actual counted work boundaries and preserve the exact client-issued token. Exercise EC-PROGRESS-1 guard controls before using the adapter for evidence: receive real pre-cancel progress, order cancel ingress against sends, advance the still-draining writer and queue callbacks, inspect all frames through exit and a later successful call, preserve concurrent unrelated progress and reject queued/late callbacks after cancel or success/error settlement. Hold an old request callback, admit a new request on the same session (including token reuse where the control permits), observe its own progress, then release the old callback and prove no old or misattributed frame. Bind callbacks to request lifetime identity even if token values coincide. Cover integer zero, string tokens, distinct request IDs, no token, bool rejection, counter reset, backpressure and disconnect. Coalesce bounded strictly increasing updates, omit unknown totals and keep workers off the wire. Label emission as synthetic. For tokenless timeout attempt the native feasibility/outcome probe without adding a token. A shortened deadline may establish mechanics only.

Adopt on an actual client-issued token and correlated visible advance or mitigated measured timeout. Decline only when observations establish neither benefit for this pair. A completed short tokenless invocation needs no A/B and records display/reset as inapplicable. A tokenless timeout requires observed absence of a usable native token path and evidence neither benefit is realizable for that invocation. Missing native status evidence when needed, incomplete duration/deadline, unavailable client or inconclusive comparison leaves open with the missing observation, owner and next condition.

### SL-3 — Compatibility docs sweep
- **Scope**: Publish operation-specific cancellation effects and the measured pair disposition.
- **Owned files**: `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `scripts/validate_mcp_measure_note.py`, `tests/docs/test_mcp_measure_note.py`
- **Interfaces provided**: operator note and IF-0-MEASURE-1 closeout
- **Interfaces consumed**: MEASURE receipt contract, July storage and wire observations, named-client observations or open record
- **Parallel-safe**: no
- test: Use the owned receipt-to-doc validator to reject an edited disposition, fabricated adoption or decline on open evidence, omitted open reason/owner/condition, swapped staged/selected citations, logging fixture rows as request commits, and missing post-cancel operation effects. Positive controls include valid open and measured dispositions.
- impl: Derive the V14 MEASURE note from both validated originals before invoking the integrated suite. Record cancel/drain results by operation, evidence kind, pair, computed disposition, implementer and any missing observation with owner and next condition. Preserve historical rows and existing support claims. Implement `validate_mcp_measure_note.py --manifest … --root … --doc …` as a read-only comparison of one delimited MEASURE section against normalized originals and their digests. Check storage and disposition claims independently and reject contradictory or extra claims inside that section. Use fixed diagnostic codes.
- verify: Run the focused docs tests and validator. Then invoke the effective suite exactly once in the fresh phase root introduced in SL-1, with the note and both original receipts already present. Replay bounded cancellation and fixture controls with separate scratch outputs, validate both originals and the note, and reduce acceptance last. Preserve originals and the note when required evidence leaves the phase open.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-3.1 | test | (none) | `tests/docs/test_mcp_measure_note.py` | receipt-to-doc falsifiers | focused docs check |
| SL-3.2 | impl | SL-3.1 | `scripts/validate_mcp_measure_note.py`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md` | (none) | focused note validator |
| SL-3.3 | verify | SL-3.2 | `tests/docs/test_mcp_measure_note.py` | operator note and disposition audit | effective suite once |

## Verification

Planning intake checks: discover these commands and the effective suite from frontmatter. Phase-owned commands and selectors are implemented during execution.

- `git ls-files --error-unmatch pyproject.toml uv.lock`
- `git diff --check`

Execution-only lane commands after admission and locked development provisioning. The collector runs at SL-2 outside integrated verification and produces the runner-stamped original for EC-MEASURE-3. The fenced commands include future phase-owned paths. The effective suite is discovered from frontmatter and runs only at SL-3.

```bash
bash -n scripts/check_mcp_protocol_phase.sh
bash scripts/check_mcp_protocol_phase.sh MEASURE --collect-measure-storage
```

Choose one collection mode before creating the write-once `client-progress.json`.

- Offline qualification uses `--offline`. It starts no client and records a skipped version probe with an open disposition.
- A version-only collection omits both mode flags. It tries the local version command and records version unavailability if the probe cannot establish the version. This mode grants no native invocation authority.
- Native collection requires separate fixture-only subscription approval, zero client and indexer USD limits, and a private `native-authorization.json` matching the approved SHA-256, pinned executable, observer, and launcher. Supply the approved digest via `--native-approval-sha256`. The launcher and reader accept `approved_subscription_fixture_only` for native collection. Local fixture qualification uses the offline mode. A later authorized collection needs a fresh admitted evidence root if the original was already created.

```bash
# Offline qualification
uv run --locked --extra dev python scripts/collect_mcp_client_progress.py --stage measure --manifest "$MCP_PROTOCOL_RUN_MANIFEST" --root "$MCP_PROTOCOL_EVIDENCE_ROOT" --offline
# Separately authorized native collection, in place of the offline command
uv run --locked --extra dev python scripts/collect_mcp_client_progress.py --stage measure --manifest "$MCP_PROTOCOL_RUN_MANIFEST" --root "$MCP_PROTOCOL_EVIDENCE_ROOT" --native-approval-sha256 "${MCP_PROTOCOL_NATIVE_APPROVAL_SHA256:?}"
```

All three collector modes claim the private evidence root before invoking a client or publishing an original. Keep the claim and any native-start record after interruption. Review settlement and use a fresh admitted evidence root for a retry.

Each full arm consumes its single mutation allowance before dispatch. Retain that claim for the lifetime of the private arm directory, including launcher restarts. The observer receives a fresh private arm key. It must derive `call_sha256` from the actual typed full-call wire ID using the launcher's `call_digest` contract and report the corresponding `arm_id` in `mcp_measure_native_observer.v2`. For the status-only arm, report a null full-call digest. Keep the key and raw ID out of receipts. A completed synchronous call must encompass its correlated writer duration to within one integer millisecond of observer resolution and cannot have an active cancellation. A timeout may precede writer drain. The observer must drain its supervised process tree before returning. The collector checks the remaining observer process group before releasing the fixture.

```bash
uv run --locked --extra dev python scripts/protocol_receipts.py check-client-original --phase MEASURE --manifest "$MCP_PROTOCOL_RUN_MANIFEST" --root "$MCP_PROTOCOL_EVIDENCE_ROOT"
uv run --locked --extra dev python scripts/validate_mcp_measure_note.py --manifest "$MCP_PROTOCOL_RUN_MANIFEST" --root "$MCP_PROTOCOL_EVIDENCE_ROOT" --doc docs/status/MCP_COMPATIBILITY_EVALUATION.md
bash scripts/check_mcp_protocol_phase.sh MEASURE
```

Use the driver’s serial pytest helper with landed WIRE plugin isolation, explicit selectors, sanitized output and private scratch. Focused receipt, cancellation, collector and docs checks select respectively `tests/test_mcp_protocol_receipts.py`, `tests/test_mcp_sync_cancellation.py`, `tests/test_mcp_client_progress_collector.py`, and `tests/docs/test_mcp_measure_note.py`, `tests/docs/test_mcpeval_surface_matrix.py` and `tests/docs/test_mcpeval_evidence_contract.py`. Preserve the normal 35% discovery floor. Bind `verification.json` to effective suite/log digests and attach original operational observations with `verification_evidence.append_evidence_entry(doc_path, entry)`. Required missing observations fail verification. Preserve independently passing cancellation evidence and the operator note when MEASURE remains open.

## Execution Notes

One named client/version, reference repo, operation and predeclared ceiling. The default is $0 for indexer and client separately. Account or subscription presence grants no inference, data transfer or spend authority. Record authorization/config class and cost by component. Share 120 minutes with the conditional delivered replay: 15 setup, 5 cheap call, at most four serial full runs of 20 minutes each, and 20 drain/cleanup. Reserve slots for baseline, completion control if needed, emission arm and conditional delivery. Stop admitting at limit, track drain/overrun and verify child exit. Expansion requires owner authority or the result stays open. Track wheel provisioning separately within roadmap budgets.

Check available memory, swap, load, cores, pressure and effective cgroup limits/usage before each run and after admission. Use repo-wide project admission for heavy work, private lock and documented cross-user coordination or authorized CI. Defer if unreliable. Track owner, host, capped command, PID/job, private log and exit status. Use serial tests and one build/index at a time; cap native pools at two, effective backend/probe manager workers at two and manager memory at 512 MiB. Constrain the process tree to 2 CPUs/4 GiB. Record effective caps, peak backend/worker RSS, pressure, evictions and index quality. Wrong settings fail preflight. Report proof cost above about five minutes, retain independent failure evidence and follow interruption rules without automatic retries.

Use 0700 external run and retained install directories and exclusive atomic 0600 receipt publication. Reject reuse, traversal and symlinks. Bind receipts to schema, nonce, EC/owner, timestamp, separate observations, source/verifier revision, lock and wheel digests or declared fixture runtime, harness, fixture/config hash, revision/client, effective caps, timing, counters, verdict and sanitized capture digest. Compare actual correlated scalar values and seeded sentinel absence in memory. Persist allowlisted normalized fields only, including typed token presence and zero, fixture-relative labels and independent reader/contender IDs. Exclude raw frames, native UI streams, personal profile data, credentials, environment and command dumps, prompts, replies, source, arguments/results and provider payloads from receipts, scratch artifacts, logs and test reports. Use synthetic short-lived credentials and fixture-only data.

No-doc-change decision for README, CHANGELOG and release notes. This phase records evidence in the compatibility evaluation and leaves installation and release guidance current. Runtime handlers, dependency files, generated outputs, release and support surfaces and existing regression fixtures are read-only. PROGRESS owns production progress changes. TASKS, product wiring, releases, production configuration, live inference, #107 and chunker 8 require their own authority and evidence.

## Spec Closeout Plan

- schema: `spec_delta_closeout.v1`
- decision: `canonical_spec_update`
- target surfaces: `docs/status/MCP_COMPATIBILITY_EVALUATION.md`
- evidence paths: `july-storage.json`, `client-progress.json`
- redaction posture: `metadata_only`
- downstream handling: `none`

Evidence paths are relative to the private run root. Malformed evidence blocks closeout as `contract_bug`.

## Acceptance Criteria

- [ ] EC-MEASURE-1 — active-writer silence is exercised by the scoped, staged and summary cancellation cases through transport EOF. Inactive cancellation, related outbound messages or duplicate unrelated replies falsify the observation. `test_july_cancel_session` covers retained entrypoint reachability and unknown and completed cancellation IDs.
- [ ] EC-MEASURE-2 — proven by the effective suite's scoped, staged and batch cancellation cases and `july-storage.json`, falsified by contradictory publication, batch or independent lock evidence.
- [ ] EC-MEASURE-3 — proven by the authorized collector command and effective suite validation of `client-progress.json`, falsified by a missing real full-operation duration, native deadline, client identity or July negotiation.
- [ ] EC-MEASURE-4 — proven by `bash scripts/check_mcp_protocol_phase.sh MEASURE` and the owned `scripts/validate_mcp_measure_note.py` receipt-to-doc check, falsified by unmatched comparison, unsupported disposition or missing per-operation storage effects.
