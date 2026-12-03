---
phase_loop_plan_version: 1
phase: TOOLS
roadmap: specs/phase-plans-v14.md
roadmap_sha256: 5ae4b86f30a2ada4c9051fb8717ea51334dc476b3449b3d483b95e5597d8a2d3
automation:
  suite_command: bash scripts/check_mcp_protocol_phase.sh TOOLS
---

# TOOLS: Validate tool results and correct dispatch errors

## Context

The merged roadmap at 545cabb defines acceptance. The independently reviewed WIRE plan at 5f41888 and the provisional implementation at f9983f9 inform handoff. At that implementation, the serial driver only selects WIRE and the receipt CLI implements preflight/verify over a single installed identity. TOOLS extends those entry points and adds independent baseline and candidate bindings. At revision time origin/main is 545cabb and lacks f9983f9. Revalidate the actual WIRE landing and accepted receipt under IF-0-WIRE-1/2 before implementation. Provisional source inspection cannot close either gate.

## Interface Freeze Gates

- [ ] IF-0-WIRE-1 — After WIRE lands, record its merged SHA and accepted `wire.json` linkage. Check the wheel provision/replay flags, child identity witness, SDK 2.3.0 pair, Python ≥3.14, caps, catalog order and July/November serialized envelopes against the reviewed plan and provisional interfaces.
- [ ] IF-0-WIRE-2 — Revalidate the landed driver, verifier interpreter, manifest keys, reporter, receipt CLI, schema, and case vocabulary before assigning implementation. Record concrete paths and commands and reconcile/re-review drift that changes this plan. Verify the roadmap hash. WIRE acceptance and this plan's independent review are prerequisites for implementation.
- Provisional handoff to compare at landing. `scripts/release_smoke.py --protocol-provision --source-checkout … --source-revision … --install-root …` builds and retains the candidate. Replay uses `--protocol-only --wheel --wheel-path … --wheel-sha256 … --install-root … --wire-receipt …`. The driver admits `mcp_protocol_run.v1` via `scripts/protocol_receipts.py preflight --phase WIRE --manifest … --root …`, uses the absolute `MCP_PROTOCOL_VERIFIER_PYTHON` and `tests.mcp_protocol_case_report`, and closes with read-only `verify`. Compare source/verifier revisions, lock, fixture, config, caps, scenario sets and install-record identity, plus `mcp_protocol_wire.v1` case bindings. Confirm WIRE's accepted evidence is reachable from the landed handoff before accepting the baseline.
- [ ] IF-0-TOOLS-1 — Freeze the catalog-derived Draft 2020-12 matrix and projected `tool-outcomes.json`. Use WIRE's `<phase>.<operation>.<mode>.<outcome>` IDs with independent protocol, fixture and evidence-kind keys. Retain applicable sync IDs and known task schema shape IDs as TASKS parity inputs. TASKS adds actual `task_result` retrieval.
- [ ] IF-0-TOOLS-2 — Freeze real PMCP `before` and `after-tools` checkpoints with independently admitted identities and upstream digests, plus the deliberate authenticated unknown-name escape contract. TASKS consumes both checkpoints and extends the exception boundary for forbidden augmentation.

## Lane Index & Dependencies

SL-0 — Receipt and matrix plumbing
  Depends on: (none)
  Blocks: SL-1, SL-2, SL-3
  Parallel-safe: no

SL-1 — Consumer evidence and PMCP checkpoints
  Depends on: SL-0
  Blocks: SL-3
  Parallel-safe: no

SL-2 — Catalog, dispatch and installed outcomes
  Depends on: SL-0
  Blocks: SL-3
  Parallel-safe: no

SL-3 — Docs sweep and compatibility closeout
  Depends on: SL-0, SL-1, SL-2
  Blocks: (none)
  Parallel-safe: no

## Lanes

### SL-0 — Receipt and matrix plumbing
- **Scope**: Extend landed WIRE admission and evidence validation for TOOLS while preserving the WIRE invocation.
- **Owned files**: `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/mcp_protocol_case_report.py`, `tests/test_mcp_protocol_receipts.py`
- **Interfaces provided**: TOOLS receipt contract
- **Interfaces consumed**: IF-0-WIRE-1 (pre-existing), IF-0-WIRE-2 (pre-existing), roadmap driver contract (pre-existing)
- **Parallel-safe**: no
- test: Prove verifier rejection at its production checks for missing/deselected/skipped/duplicated cases, forged checkpoint link, mismatched wheel/backend/gateway/fixture/revision, incomplete observation, inconsistent case/variant and unreachable-without-reason. Run two mutations of passing inputs through production acceptance. Preserve valid case IDs, bindings, collection and integrity digests. Substitute a blanket listed object schema and require rejection at the same schema predicate using malformed negative payloads. Relabel a real injected writer as packaged while retaining injection/launch provenance. Reject it at the packaged provenance predicate, which requires independently admitted fresh-entrypoint identity and zero injections. Require both untouched controls to pass. Test contaminated keys, values, logs and unsafe/stale destinations using a separate checker-control root.
- impl: Extend `preflight` and read-only `verify` for TOOLS. Bind distinct baseline and candidate source, lock, wheel digest, install root, expected identity and cases independently of receipts. Preserve WIRE validation. In the serial driver admit and verify the preserved before reference and the already provisioned candidate before running any candidate installed case. Run catalog/wire and packaged-effects cases, replay after-tools on that same retained candidate and verify all required receipts. Require an original pre-landing before receipt on the exact baseline runtime and gateway configuration, retaining its own run nonce and digest. Reuse it by validated reference. Collect before separately in SL-1, before the unknown-name dispatch edit, from the clean landed WIRE identity. The final suite consumes that immutable receipt by reference.
- verify: Run focused receipt controls and shell syntax check, then inspect final driver selection and sanitized result/log projection.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-0.1 | test | (none) | `tests/test_mcp_protocol_receipts.py` | TOOLS positive and fail-closed controls | focused serial command below |
| SL-0.2 | impl | SL-0.1 | `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/mcp_protocol_case_report.py` | (none) | `bash -n scripts/check_mcp_protocol_phase.sh` |
| SL-0.3 | verify | SL-0.2 | `tests/test_mcp_protocol_receipts.py` | receipt controls | focused serial command below |

### SL-1 — Consumer evidence and PMCP checkpoints
- **Scope**: Collect real before and candidate gateway observations on disposable matched environments.
- **Owned files**: `tests/smoke/test_mcp_pmcp_consumer.py`, `tests/test_mcp_tool_output_matrix.py`
- **Interfaces provided**: PMCP checkpoint contract, accepted before checkpoint
- **Interfaces consumed**: IF-0-WIRE-1 (pre-existing), TOOLS receipt contract
- **Parallel-safe**: no
- test: Require a successful forwarded ordinary call on each run, attempted-local evidence with zero correlated downstream frames, and direct STDIO paired observations for unexposed methods. Reject incorrect local/forwarded attribution, stale catalog/configuration and substitution of a direct SDK client for the gateway.
- impl: Use the real installed PMCP candidate (inspect 3.0.3 first) and its actual catalog/describe/invoke/task wrappers. Resolve package, version, executable and config from the manifest, with one installed fixture backend, synthetic auth, private config/home and no ambient servers. Reuse provisioning patterns from `scripts/v13_pmcp_pilot.py`; retain payloads only in memory. Record normalized observations at the gateway and backend ingress/egress, including actual negotiated era, correlation, forwarded/local/unexposed status, code, tool flag, retry and usable outcome. Attempt gateway operations through real exposed APIs, and document reason plus direct server proof for unexposed paths. Capture before on the landed WIRE backend: successful calls, unknown tool/method, invalid args, capacity, forbidden mode, unauthenticated/wrong-secret task RPCs, active/terminal/raced cancel, unknown ID, invalid cursor, normal/failed result and later authorized calls, in configured/unconfigured gate sessions. Measure baseline behavior as observed. Pin and production-verify the receipt before SL-2 starts the unknown-name dispatch edit. Baseline and candidate use matched gateway/configuration and scenario identity, with separate backend identities.
- verify: Admit the original before receipt with observed forward/local attribution and a successful ordinary call. SL-3 owns candidate replay and stability comparison. Direct November and July must independently pass even if PMCP negotiates one era or handles the name locally.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-1.1 | test | (none) | `tests/test_mcp_tool_output_matrix.py`, `tests/smoke/test_mcp_pmcp_consumer.py` | independently author matrix expectations and fixtures before PMCP capture, plus gateway attribution and controls | checkpoint command below |
| SL-1.2 | impl | SL-1.1 | `tests/smoke/test_mcp_pmcp_consumer.py` | (none) | checkpoint command below |
| SL-1.3 | verify | SL-1.2 | `tests/smoke/test_mcp_pmcp_consumer.py` | before checkpoint, required lane output | checkpoint command with before |

SL-3 runs after-tools using the exact wheel retained by SL-2. SL-1 and SL-2 safe work can proceed independently, with serial execution and one dispatcher integrator. Only SL-2.3 consumes the accepted before receipt. If SL-1 is pending, finish SL-2.1/2 and hand back at SL-2.3 until the receipt is verified. A failed after-tools observation holds the unknown-name landing. Preserve the independently landable safe commits.

### SL-2 — Catalog, dispatch and installed outcomes
- **Scope**: Align listed schemas, annotations and safe dispatch with serialized behavior and prove effects from the installed entrypoint.
- **Owned files**: `mcp_server/cli/stdio_runner.py`, `mcp_server/cli/tool_handlers.py`, `tests/test_mcp2_stdio_wire.py`, `tests/test_tool_schema_handler_parity.py`, `tests/docs/test_mcpmeta_tool_metadata_contract.py`, `tests/docs/test_mcpstruct_call_tool_contract.py`, `tests/test_stdio_tool_descriptions.py`
- **Interfaces provided**: IF-0-TOOLS-1, candidate dispatch and packaged observations
- **Interfaces consumed**: IF-0-WIRE-1 (pre-existing), IF-0-WIRE-2 (pre-existing), TOOLS receipt contract, accepted before checkpoint (SL-2.3 only)
- **Parallel-safe**: no
- test: Drive the actual SDK-backed list/call path and the installed fresh-entrypoint effects cases below. Inject failures below dispatch and count auth/setup/store/handler calls. Preserve real converter and serialization. At both exception boundaries inject sentinel-bearing arbitrary exceptions and ordinary `MCPError(-32602)` independently. Assert their safe envelopes and no leakage in message, data, text, structured content. TASKS owns worker-status sanitization in `task_runtime.py` and worker finalizers, including `tests/test_mcp2_stdio_wire.py::test_failed_task_work_marks_the_task_failed` and its raw status/result expectations. TOOLS preserves that assertion and treats task observations at PMCP as unchanged controls under metadata-only capture. Inject secret/path/provider content and prove the injection points ran. Include malformed-envelope controls through SDK validation.
- impl: Own the lower-boundary sanitization in `handle_search_code` (including its client validation projection) and `handle_summarize_sample` in `tool_handlers.py`, as well as the two runner catches. Keep safe domain causes and allowed-category guidance. Replace raw query, invalid category value and service exception details at their public projection. Sanitize nested per-file failures before building the aggregate sample response, including local I/O failure details if reachable. Give a single integrator `_build_tool_list`, `_SEMANTIC_REFUSAL_SCHEMA`, `_payload_is_error`, `_to_call_tool_result`, `call_tool` and `_make_call_tool_handler`. Update catalog descriptions with conditional side effects and possible egress. Use explicit, mutually exclusive payload branches. A null file error on successful reindex retains its success semantics. Move the protected-call auth check before input schema validation, task request preparation and lazy setup, while preserving public list and ordinary handshake and protecting direct dispatcher callers. Validate known tool arguments with safe field/rule guidance and without input values. Resolve unknown names after auth and before setup/store access. Use a narrowly identified dispatch-owned error, with code -32602 and ordered static public names in `error.data.available_tools`, and explicit passthrough at both tools/call catches. Scope the escape by origin/type, never numeric code alone. Preserve the safe public cause on genuine domain errors, generic safe details and full-capacity text-only retry guidance without an outer error. Keep SDK unknown-method -32601 and defer forbidden mode changes to TASKS. Keep schema, sanitization and effects commits separable from the PMCP-gated change.
- verify: Use the focused catalog/output and wire companion selectors and the installed candidate case matrix. Require setup-fault observation and zero setup/store touches on denial/unknown name, and a positive known-valid setup/dispatch control. Compare unauthenticated known-invalid and unknown envelopes. Prove a fresh gate resets and ordinary handshake/list are still usable.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-2.1 | test | (none) | `tests/test_mcp2_stdio_wire.py`, `tests/test_tool_schema_handler_parity.py`, `tests/docs/test_mcpmeta_tool_metadata_contract.py`, `tests/docs/test_mcpstruct_call_tool_contract.py`, `tests/test_stdio_tool_descriptions.py` | ordinary errors and annotations | source-only focused selectors below |
| SL-2.2 | impl | SL-2.1 | `mcp_server/cli/stdio_runner.py`, `mcp_server/cli/tool_handlers.py` | safe schema, annotation, auth/validation and sanitization commits | source-only focused selectors below |
| SL-2.3 | impl | SL-2.2, SL-1.3 | `mcp_server/cli/stdio_runner.py` | authenticated unknown-name escape commit | source-only dispatch selectors below |
| SL-2.4 | verify | SL-2.3 | (none) | provision and preflight clean candidate, then run dual-era matrix and installed witnesses | focused serial command below with admitted candidate manifest |

SL-2.1 updates the raw RuntimeError expectation in `test_handler_exceptions_stay_tool_error_results` and the hint assumptions in `test_annotations_match_read_only_posture`. Keep the focused selectors in the driver. Stage tests for SL-2.2 separately from unknown-name assertions needed in SL-2.3. SL-2.4 owns wheel construction, private installation, pinning source/lock/digest and boot witness before any installed selector. Supply that exact retained artifact and install identity to SL-3. Keep source fixtures independently runnable during safe work.

At handoff reconcile roadmap ownership. SL-0 preserves WIRE while extending its driver. SL-2 owns TOOLS edits, TASKS owns task assertions, and MEASURE owns instrumentation. Run the focused ordinary-call selector during iteration and the full roadmap wire companion in the integrated gate.

SL-1 owns and supplies the matrix fixtures and expectations to SL-2 independently of PMCP availability. SL-2 consumes them without editing them. For SL-2.1 use only the focused pytest options below with `tests/test_mcp2_stdio_wire.py::test_handler_exceptions_stay_tool_error_results` and `tests/test_tool_schema_handler_parity.py::test_annotations_match_read_only_posture`. In the output matrix use the same focused serial pytest options with explicit selectors for `test_source_catalog_and_sanitization` in SL-2.2 and `test_source_unknown_name_escape` in SL-2.3. Put installed cases in separate selectors within the matrix so source-only checks cannot start a packaged child.

#### Outcome inventory

Read actual serialized lists in independent November and July sessions. Compare ordered names to the public catalog and derive the schema-bearing set from each observed list. Fail on new or uncovered names. Validate each listed schema itself and each emitted structured object with Draft 2020-12. Count matching alternatives at each applicable `oneOf`, requiring exactly one on positives. Use independent expected flags, JSON text presence/value and legacy array wrapping. Decode pre-structured text and compare the expected list/object, and record actual field absence by revision rather than assuming it. Preserve existing text-only input-schema validation. Explicitly inventory the auth gate, initialization error, handler result, generic dispatch and empty-response producers per tool, with observed path entry or an exclusion reason supported by control flow. Handshake returns before shared dispatch. RPC faults have no tool result schema.

In separate raw STDIO sessions explicitly negotiate and assert `2024-11-05` and `2025-03-26`. On each, call real lexical search on a ready fixture with a known hit and normal list-shaped text, and call a real object-producing tool such as ready `get_status`. Decode raw `content[0].text` and compare independently against fixture expectations for the list and object (including hit identity and object fields), before any SDK normalization. Record the actual raw presence/absence of `structuredContent` and, if present, validate it against the negotiated catalog schema and assert its expected object shape, including the list wrapper where applicable. Also assert raw `isError`, RPC success and case correlation. Keep the separate November/July case inventory and include protocol keys for each legacy observation.

Freeze real checker positive IDs such as `tools.tools_list.sync.catalog` and `tools.write_summaries.sync.overwrite` with separate protocol, fixture and provenance keys. Use those same admitted IDs for the SL-0.1 blanket-schema and relabeling controls.

For nested failures use distinct required cases on the real serialized tools/call path. Trigger the timeout with a controlled executor/barrier and shortened deadline through real `handle_search_code`; verify service entry and release/drain the worker. Independently raise a sentinel-bearing exception inside `execute_search_service`, then pass a sentinel category in a structurally valid friction request through real option normalization and show the service was not called. For sample, exercise batch-provider failure and record the recovery path. Separately make FileBatchSummarizer.summarize_file_chunks raise a sentinel-bearing exception for one selected file while its sibling succeeds. Require the per-file error in the serialized mixed outcome and witness both file calls. For each assert the specific safe cause, applicable schema and observed error flag, and scan raw serialized frames, decoded JSON text and every nested structured key/value for all seeded query/category/provider/path/secret sentinels. A generic outer dispatch exception case cannot satisfy these IDs.

| Tool | Cases beyond the reachable common producers |
|---|---|
| `symbol_lookup` | Real definition, ready not-found, invalid scope/path, unavailable and stale/degraded coverage where reachable. |
| `search_code` | Lexical hit, deterministic local semantic hit, ready empty, degraded coverage, unavailable and served-stale generation with original metadata, whitespace error/details, both semantic refusal codes with empty results, profile/source and reason/remediation, shared dispatch error including safe details/tool. Success allows absent code and a legitimate different code. Exclude exactly the two refusal codes from the success alternative. Reject contradictory or malformed result/refusal combinations. |
| `get_status` | Empty arguments, ready/unready repositories, initialization failure and cold effects. |
| `list_plugins` | Empty arguments, actual availability/counts and dispatch failure induced below the availability handler. |
| `reindex` | File, scoped merge, staged full, unchanged/failed/invalid path, conflicting scope, unavailable/full-rebuild-required, outside selected repo, whole-repo legacy task refusal, nullable file error and cancelled merge-note/counts/unpublished shapes. |
| `write_summaries` | Success, backend unavailable, readiness/SQLite refusal, writer busy/rebuild with zero and positive attributed commits, cancelled shapes, zero-work sync persisted true vs task persisted false. |
| `summarize_sample` | Requested path/conflicting scope, persistence off/on, backend/path/readiness refusals and busy/rebuild during persistence. |
| `handshake` | Right/wrong secret, disabled gate, invalid/missing arguments and absence of supplied secret in every observable output. |

Use real writer-produced or declared injected shapes for known task outcomes. Keep actual final retrieval and races in TASKS. Assert malformed negative payloads and restrict extra fields at branch boundaries. Never add a catch-all object.

#### Hints and reachability

Pin literal four-hint values per name in the test and record reasons. Values below are ordered read-only, destructive, idempotent, open-world. The conditional destructive entries must resolve to literal booleans before catalog freeze from the overwrite/deletion witnesses, including conditional writer capability. A packaged refusal cannot establish a non-destructive invariant. Stronger claims require an invariant and a path-entered control. Compare annotations across configs and revisions.

| Tool | Starting values | Effect to trace |
|---|---|---|
| `symbol_lookup` | true, false, true, false | Local lookup and readiness. |
| `search_code` | false, witness, false, true | Semantic provider and eligible warmup, at most five enqueues with writer/store. |
| `get_status` | false, false, false, true | Cold generation lease/directory creation and configured Qdrant contact. |
| `list_plugins` | true, false, true, false | Local inventory and availability. |
| `reindex` | false, true, false, true | Scoped replacement/deletion, staged publication and configured embedding/Qdrant. |
| `write_summaries` | false, witness, false, true | Provider work and committed summaries. |
| `summarize_sample` | false, witness, false, true | Provider work and optional durable writes. |
| `handshake` | false, false, false, false | Process authentication state. |

Use separate cold and ready fresh installed entrypoint processes, disposable registered repository and eligible unfilled chunks. Configure only permitted deterministic local endpoints, exercise lexical/semantic search, explicit summaries, sample with/without persistence, reindex and cold status, and inspect provider/request counters, actual admission and independent fresh-reader commits, generation/lease effects and semantic-resource initialization. Check November task admission where exposed; record July capability absence. Record every prerequisite met or absent and distinguish a request admitted from a provider invoked or a row committed. No package-global injection in packaged cases. For conditional writer capability use separately labeled injected handler fixtures declaring resolved context, real SQLite store, generation fence, writer and local provider. Trace the stateless writer dependency on module-level SQLite and retain packaged refusal if observed. For each mutation-capable route seed existing derived state on fixture keys, including an obsolete summary and outdated fingerprint that make a chunk eligible despite the existing row, plus a semantic mapping and local Qdrant point for replaced/deleted source. Use fresh readers before and after the call, and after queued search work settles, to compare the same chunk IDs, old/new summary and fingerprint, published generation, semantic mappings and point presence/value. Exercise search warmup, explicit summaries and sample with persistence against the seeded rows when the writer route is reachable. Use successful batch sample with persistence off and packaged writer refusal as unchanged-state controls. Separately force batch failure followed by per-chunk success with persist=false on the stale fingerprint fixture. Witness fallback entry and success, then use a fresh reader to compare the same row and semantic mappings. Derive the hint and compatibility record from that outcome. For reindex amend/remove indexed source and witness replacement/deletion of prior derived rows and applicable semantic points, alongside new publication. Use separate observations for reindex embedding and configured status Qdrant. Distinguish insertion, overwrite, deletion and no mutation per tool; row-count growth alone cannot establish any overwrite or deletion. Set destructiveHint true whenever an existing derived value can be overwritten/deleted through a reachable packaged or conditional path; false requires a tested invariant over the applicable paths. Keep observation IDs and effect counters in the projection, with seeded values compared in memory. Preserve search warmup behavior and avoid wiring currently unreachable writes without the owner's approval.

### SL-3 — Docs sweep and compatibility closeout
- **Scope**: Run candidate qualification and update the compatibility record from observed outcomes.
- **Owned files**: `docs/status/MCP_COMPATIBILITY_EVALUATION.md`
- **Interfaces provided**: canonical scope and compatibility record, IF-0-TOOLS-2
- **Interfaces consumed**: TOOLS receipt contract, PMCP checkpoint contract, accepted before checkpoint, candidate dispatch and packaged observations, IF-0-TOOLS-1
- **Parallel-safe**: no
- test: Check historical v8 anchors remain intact and compare each dated qualification row with the admitted evidence kind, version/revision, launch path, verdict and limits.
- impl: Consume SL-2's preflighted retained wheel without rebuilding, run the after-tools checkpoint in the integrated suite, compare ordinary calls and unchanged task outcomes against before, and record the observed ordered catalog, effects, retained refusal semantics and caller migration for the unknown-name error. Label packaged/refused/injected capabilities, local PMCP short circuits and untested combinations. Record stage disposition and receipt digests, avoiding wider support claims.
- verify: Reconcile documentation against verified receipts, inspect suite and log digest and rerun affected doc-contract checks as needed.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-3.1 | test | (none) | `docs/status/MCP_COMPATIBILITY_EVALUATION.md` | dated claim linkage audit | focused doc selector below |
| SL-3.2 | impl | SL-3.1 | `docs/status/MCP_COMPATIBILITY_EVALUATION.md` | (none) | effective suite from frontmatter |
| SL-3.3 | verify | SL-3.2 | `docs/status/MCP_COMPATIBILITY_EVALUATION.md` | claim and receipt audit | focused doc selector below |

## Verification

Discover the intake commands below and resolve the suite argv from frontmatter. Verify the runner-stamped suite/log binding and attach original observations through `verification_evidence.append_evidence_entry(doc_path, entry)`.

- `git ls-files --error-unmatch pyproject.toml uv.lock`
- `git diff --check`

## Execution Notes

The PR #172 board repair extends SL-2 ownership to
`mcp_server/core/repo_resolver.py` for typed scoped-rebuild failure
reporting and to the existing TOOLS evidence helpers
`tests/mcp_tool_effect_evidence.py` and `tests/test_mcp_packaged_effects.py`
for normalized observations. Runtime changes require a new wheel and
gateway comparison. The original checkpoints and dated sequencing
decision retain their existing identities.

The follow-up ruling extends the same integration lane to
`mcp_server/storage/git_index_manager.py` and `mcp_server/cli/task_reindex.py`
for owner-checked failure effects and worker result projection. TASKS owns
retrieval, settlement and worker status behavior.

Use the landed WIRE provisioning flags after revalidation. Use a private retained install per digest, clean source and lock, external cwd, and WIRE boot-origin preflight before first frame. Use isolated local backend homes, registries and allowlisted roots. Keep verifier identity separate from each runtime identity. Freeze before and candidate scenario manifests independently, keyed by phase/case/era/fixture and evidence kind. Receipt fields include nonce, owner, source/lock/wheel identity, fixture/config digest, protocol/client, effective caps, timing, counters and sanitized digest. Link checkpoints across run identities by independently expected digests. Use fresh 0700 directories and exclusive 0600 publications, reject symlinks/traversal/overwrite, and assert raw equality and sentinel absence in memory. Publish only metadata, and keep raw subprocess streams, failure diagnostics, source, args/results, credentials, paths and provider payloads out of logs and receipts.

Focused commands use the admitted absolute locked verifier interpreter, after locked development provisioning. The driver runs the roadmap TOOLS selectors plus receipt controls, auth/task/rebuild regressions as focused companions, and independent read-only receipt validation. No required case may skip. Keep the existing normal discovery coverage floor.

```bash
"${MCP_PROTOCOL_VERIFIER_PYTHON:?}" -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report -q tests/test_mcp_protocol_receipts.py
"${MCP_PROTOCOL_VERIFIER_PYTHON:?}" -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report -q tests/test_mcp_tool_output_matrix.py tests/docs/test_mcpmeta_tool_metadata_contract.py tests/docs/test_mcpstruct_call_tool_contract.py tests/test_stdio_tool_descriptions.py tests/test_mcp2_stdio_wire.py::test_handler_exceptions_stay_tool_error_results tests/test_tool_schema_handler_parity.py::test_annotations_match_read_only_posture
MCP_PROTOCOL_CHECKPOINT=before "${MCP_PROTOCOL_VERIFIER_PYTHON:?}" -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report -q tests/smoke/test_mcp_pmcp_consumer.py
"${MCP_PROTOCOL_VERIFIER_PYTHON:?}" -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -q tests/docs/test_mcpeval_surface_matrix.py tests/docs/test_mcpeval_evidence_contract.py tests/docs/test_mcpeval_prompt_pack.py
```

For the candidate checkpoint the driver assigns `after-tools`. Set `MCP_PROTOCOL_PHASE=TOOLS`, `MCP_PROTOCOL_RUN_MANIFEST` and `MCP_PROTOCOL_EVIDENCE_ROOT` from admitted inputs for standalone collection, with the same subprocess capture protections as the driver and a fresh root. Run auth/task/rebuild companions `tests/test_mcpauth_stdio_contract.py`, `tests/test_mcptasks_reindex.py`, `tests/test_mcptasks_write_summaries.py`, and `tests/test_issue_145_serve_during_rebuild.py` under the same focused serial options. README, CHANGELOG and release notes have a no-doc-change decision because TOOLS records scoped compatibility evidence without changing installation guidance, cutting a release or promoting support. Other handler paths, task runtime and task-specific wire assertions, WIRE release/probe helpers, these companion tests, generated files, dependencies, lock and release/support surfaces are read-only. Amend ownership and revalidate before expanding edits.

Reserve two serial wheel preparations at up to 20 minutes each, replay at 5 minutes per wheel and two serial 30-minute PMCP windows. Report proof cost beyond about five minutes. Use local providers with zero commercial spend. Check memory/swap, load, cores, pressure and cgroup limits/usage. Follow repo shared-compute admission, including capacity recheck, private lock and cross-user admission or authorized CI. Track owner, capped command, host, PID, private log and process-tree exit. Use serial pytest, one build/index at a time, native pools ≤2, child `MCP_MAX_PLUGIN_WORKERS=2` and `MCP_MAX_MEMORY_MB=512`, and a hard process-tree cap of 2 CPUs/4 GiB. Record peak RSS and fixture readiness. Fail wrong-cap preflight. On timeout or interruption preserve evidence and follow repo recovery rules without automatic relaunch.

## Spec Closeout Plan

- schema: `spec_delta_closeout.v1`
- decision: `canonical_spec_update`
- target surfaces: `mcp_server/cli/stdio_runner.py`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md`
- evidence paths: `tool-outcomes.json`, `pmcp-before.json`, `pmcp-after-tools.json`
- redaction posture: `metadata_only`
- downstream handling: `none`

Evidence paths are relative to the private run root. Malformed evidence blocks closeout as `contract_bug`.

## Acceptance Criteria

- [ ] EC-TOOLS-1 — proven by the effective TOOLS suite's `tests/test_mcp_tool_output_matrix.py`, falsified by a serialized uncovered name or overlapping schema branches.
- [ ] EC-TOOLS-2 — proven by `tests/test_mcp_tool_output_matrix.py` search cases, falsified by a serialized semantic refusal matching success or a real success losing metadata.
- [ ] EC-TOOLS-3 — proven by the output matrix's direct dispatch cases and both `tests/smoke/test_mcp_pmcp_consumer.py` checkpoints, falsified by a forwarded boundary mismatch, arbitrary exception escape or broken consumer control.
- [ ] EC-TOOLS-4 — proven by the installed effects matrix and `tests/docs/test_mcpmeta_tool_metadata_contract.py`, falsified by an uncatalogued side effect or a packaged success inferred from injected evidence.
- [ ] EC-TOOLS-5 — proven by `tests/test_mcp_tool_output_matrix.py` auth and counted setup cases, falsified by validation preceding auth or unknown name reaching the injected setup fault.
