---
phase_loop_plan_version: 1
phase: WIRE
roadmap: specs/phase-plans-v14.md
roadmap_sha256: 5ae4b86f30a2ada4c9051fb8717ea51334dc476b3449b3d483b95e5597d8a2d3
automation:
  suite_command: bash scripts/check_mcp_protocol_phase.sh WIRE
---

# WIRE: Prove dual-era operation from the installed wheel

## Context

Use the frozen v14 roadmap blob at `cb1cbf569:specs/phase-plans-v14.md` for planning. Start implementation only after the roadmap merges and this plan passes independent review, including the harness cross-vendor ablation requirement. Recheck the canonical roadmap hash at that point and reconcile and re-review any changed contract. Every runtime criterion remains open.

The baseline package helper stages and validates wheel bytes, creates a temporary locked environment and includes shutdown checks. Its SDK STDIO probe initializes and tests wrong-branch refusal. WIRE adds raw July startup, actual sibling-worktree refusal and persistent evidence. The development smoke currently hardcodes a repository-relative venv executable. The runner's initialization docstring attributes Tasks to all handshake dates, while the pinned SDK maps all four to the November model.

## Interface Freeze Gates

- **WIRE receipt interface**. Freeze the manifest, producer case IDs, namespaces and outcomes below before writer lanes start. Checked-in expectations and the separately provisioned private manifest supply independent expected values.
- **IF-0-WIRE-1**. The installed executable emits the envelopes and catalog below across independent connections; the packaged receipt proves real resolver and handler behavior.
- **IF-0-WIRE-2**. Freeze the phase CLI, receipt checks and reusable outcome vocabulary below. Later phases own additional producers, selectors and mandatory assertions.

Catalog order is `symbol_lookup, search_code, get_status, list_plugins, reindex, write_summaries, summarize_sample, handshake`. Pin literal expected capabilities and supported versions from the locked protocol construction before running the fixture. Keep version, name and capability checks independent of the response under test. Complete July discovery/list results contain `resultType="complete"`, integer `ttlMs=0` and `cacheScope="private"`. July omits legacy Tasks capabilities, tool `execution` and any Tasks extension.

## Lane Index & Dependencies

SL-0 — Receipt interface and serial driver
  Depends on: (none)
  Blocks: SL-1, SL-2, SL-3
  Parallel-safe: no

SL-1 — Packaged probe
  Depends on: SL-0, SL-2
  Blocks: SL-3
  Parallel-safe: yes

SL-2 — Development wire characterization
  Depends on: SL-0
  Blocks: SL-1, SL-3
  Parallel-safe: yes

SL-3 — Evidence-backed documentation
  Depends on: SL-0, SL-1, SL-2
  Blocks: (none)
  Parallel-safe: no

## Lanes

### SL-0 — Receipt interface and serial driver
- **Scope**: Implement independent run validation and evidence collection plumbing.
- **Owned files**: `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/mcp_protocol_case_report.py`, `tests/test_mcp_protocol_receipts.py`
- **Interfaces provided**: WIRE receipt interface
- **Interfaces consumed**: roadmap Verification driver contract (pre-existing)
- **Parallel-safe**: no
- test: Construct one complete positive fixture in a private test root and remove or alter one required assertion per negative case. Assert nonzero with a specific sanitized reason and confirm the target validation branch was reached.
- impl: Implement the frozen CLI, schema and pytest projections. Ship WIRE selection and reject unsupported aliases until implemented.
- verify: `bash -n scripts/check_mcp_protocol_phase.sh` and focused receipt tests.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-0.1 | test | (none) | `tests/test_mcp_protocol_receipts.py` | `test_wire_receipt_controls` | `uv run --locked --extra dev python -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report -q tests/test_mcp_protocol_receipts.py` |
| SL-0.2 | impl | SL-0.1 | `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/mcp_protocol_case_report.py` | (none) | `bash -n scripts/check_mcp_protocol_phase.sh` |
| SL-0.3 | verify | SL-0.2 | `tests/test_mcp_protocol_receipts.py` | `test_wire_receipt_controls` | `uv run --locked --extra dev python -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report -q tests/test_mcp_protocol_receipts.py` |

### SL-1 — Packaged probe
- **Scope**: Provision and exercise the real installed STDIO entrypoint with independent wire and identity observations.
- **Owned files**: `scripts/release_smoke.py`, `scripts/installed_runtime_smoke.py`
- **Interfaces provided**: packaged wire.json
- **Interfaces consumed**: WIRE receipt interface, development wire and child witness contract, release wheel/source validation and locked install (pre-existing)
- **Parallel-safe**: yes
- test: Add raw-frame assertions and an identity/cap check at child start, then ensure an otherwise valid launch from the wrong interpreter or with an omitted cap reaches and fails that check. Exercise export past child teardown.
- impl: Add separate provisioning and retained replay commands below. Use `build_wheel` once per clean runtime identity, verify with `validate_wheel_source` against that explicit source checkout, and use `_stage_wheel` and its explicit expected hash. Derive constraints from that source's lock. Retain the private wheel and locked venv outside the transient fixture. Use the real installed console script with external cwd and isolated home, registry, storage and allowed roots. Remove ambient Python paths and inherited credentials. Require the child witness below before accepting frames. Use the released probe's registration and a real reindex to create the index. Build a linked sibling via Git, verify shared common dir and retained ready default checkout, and compare symbol file/line and lexical hit to fixture source. Use an ephemeral fixture secret and a distinct wrong secret. No handler replacement or fixture inserts into the answer store.
- verify: Run the retained wheel using the Verification invocation. Capture each case below as raw JSON before SDK coercion; classify full-duplex stdout/stderr in memory, with bounded deadlines and explicit child exit.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-1.1 | test | (none) | `scripts/installed_runtime_smoke.py` | packaged cases below | standalone packaged replay below |
| SL-1.2 | impl | SL-1.1 | `scripts/release_smoke.py`, `scripts/installed_runtime_smoke.py` | (none) | standalone packaged replay below |
| SL-1.3 | verify | SL-1.2 | `scripts/installed_runtime_smoke.py` | packaged cases below | standalone packaged replay below |

### SL-2 — Development wire characterization
- **Scope**: Pin dispatch, fallback, legacy serialization and the development child runtime.
- **Owned files**: `tests/test_mcp2_stdio_wire.py`, `tests/smoke/test_mcpeval_sdk_surface.py`, `mcp_server/cli/stdio_runner.py`
- **Interfaces provided**: development case manifests, handshake-era field inventory, child witness contract
- **Interfaces consumed**: WIRE receipt interface, pinned SDK methods map and task middleware (pre-existing)
- **Parallel-safe**: yes
- test: Use actual SDK runner serialization in the development fixture, including request mode transitions and counted dispatch for invalid metadata. Use a separately labeled controlled peer for client selection/fallback. Preserve malformed-line recovery and startup rejection on incompatible middleware.
- impl: Replace hardcoded `RUNNER_PYTHON` with locked `sys.executable` and assert child interpreter/import identity before the SDK smoke. Keep source-tree imports confined to development. Implement the child witness at STDIO startup as specified below. Record literal legacy serialized key sets, initialize unknown offer, old-client JSON text decode and exposure differences. Correct `_initialization_options` docstring to explain compatibility via the pinned SDK map. Preserve dependency pin/cap and task behavior. Limit any runtime correction to a demonstrated WIRE envelope mismatch at the existing server/list/input construction sites.
- verify: Run both focused wire files serially, with the phase plugin for acceptance.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-2.1 | test | (none) | `tests/test_mcp2_stdio_wire.py`, `tests/smoke/test_mcpeval_sdk_surface.py` | development cases below | `uv run --locked --extra dev python -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report -q tests/test_mcp2_stdio_wire.py tests/smoke/test_mcpeval_sdk_surface.py` |
| SL-2.2 | impl | SL-2.1 | `mcp_server/cli/stdio_runner.py`, `tests/smoke/test_mcpeval_sdk_surface.py` | (none) | same focused command as SL-2.1 |
| SL-2.3 | verify | SL-2.2 | `tests/test_mcp2_stdio_wire.py`, `tests/smoke/test_mcpeval_sdk_surface.py` | development cases below | same focused command as SL-2.1 |

### SL-3 — Evidence-backed documentation
- **Scope**: Date historical claims and record the narrowly observed wheel/era boundary.
- **Owned files**: `docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/SUPPORT_MATRIX.md`, `specs/phase-plans-v8.md`, `tests/docs/test_mcpbase_baseline_audit.py`
- **Interfaces provided**: IF-0-WIRE-1, IF-0-WIRE-2
- **Interfaces consumed**: WIRE receipt interface, packaged wire.json, development case manifests, handshake-era field inventory, child witness contract
- **Parallel-safe**: no
- test: Assert dated audit/evaluation, historical v8 pointer, explicit evidence kind and tested/untested boundaries.
- impl: Reduce verified receipts and observed legacy keys into the status and support docs. Date earlier Tasks claims and label older-revision exposure as project compatibility. Distinguish installed package, development and controlled-peer evidence. Keep existing support tiers and document outstanding platform/client combinations.
- verify: Run the focused docs check, then let the harness run the integrated suite once in its own fresh root after docs. Reuse the digest for documentation-only verifier changes with explicit package-source identity.

| Task ID | Type | Depends on | Files in scope | Tests owned | Test command |
|---|---|---|---|---|---|
| SL-3.1 | test | (none) | `tests/docs/test_mcpbase_baseline_audit.py` | `test_v8_history_and_wire_evidence_scope` | `uv run --locked --extra dev python -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report -q tests/docs/test_mcpbase_baseline_audit.py` |
| SL-3.2 | impl | SL-3.1 | `docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/SUPPORT_MATRIX.md`, `specs/phase-plans-v8.md` | (none) | same focused command as SL-3.1 |
| SL-3.3 | verify | SL-3.2 | `tests/docs/test_mcpbase_baseline_audit.py` | `test_v8_history_and_wire_evidence_scope` | `uv run --locked --extra dev python -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report -q tests/docs/test_mcpbase_baseline_audit.py` |

## Verification

Frozen case IDs and outcome fields. IDs in each row are individually required.

| Evidence kind and owner | Cases and predicates |
|---|---|
| `packaged_stdio` SL-1 | `july_discover`, `july_symbol`, `july_lexical_hit`, `july_ready_miss`, `july_sibling_refusal`: verify correlated normal replies, exact expected location, ready miss vs `index_unavailable` / `native_search` and sibling readiness reason. |
| `packaged_stdio` SL-1 | `july_offer_retry`: first unsupported string version with capabilities, response ID equal to the rejected request ID in `-32022`, exact requested offer and supported contains July, then corrected successful exchange in the same PID. `july_first_call`: separate fresh child, real query as frame one, no discovery. `november_fresh`: independent child initializes November, receives initialized notification from client, lists and serves real hit. |
| `packaged_stdio` SL-1 | `july_catalog_transitions`: repeat complete discovery/list across unauthenticated/authenticated and unready/ready states within one secret-enabled process, with production reindex driving readiness. `july_sync_mutations`: compare ordinary and obsolete task-augmented scoped mutation on equivalent initial state, ordinary completed reply and independent post-call indexed read. `july_stream_discipline`: parse every stdout frame, no server-originated request, observe diagnostics on stderr. |
| `development_wire` SL-2 | `discover_missing_caps` (-32602), `discover_missing_version` (legacy -32601), `modern_call_missing_metadata` (-32602 with zero tool dispatch, omit required fields independently), `legacy_unknown_offer`, `malformed_recovery` (valid request after bad line), `middleware_startup_guard`. |
| `development_wire` SL-2 | `legacy_2024-11-05`, `legacy_2025-03-26`, `legacy_2025-06-18`, `legacy_2025-11-25`: raw initialize/list/ordinary call/task get/list/result/cancel behavior with correlated replies, key sets and JSON text decode. Probe legacy task creation/retrieval as exposed and record actual differences. November optional execution on exactly reindex/write_summaries. `development_child_identity`: Python >=3.14 and mcp/mcp-types both 2.3.0 in child. |
| `synthetic_peer` SL-2 | `fallback_legacy_reply`, `fallback_timeout`, `retry_version_error`: capture actual client next frame, bound timeout, prove initialize request on fallback vs modern retry with corrected metadata. |
| `checker_control` SL-0 | `receipt_controls`: independent negative fixtures below. |
| `documentation` SL-3 | `dated_wire_claims`: focused audit test passes. |

Private manifest `mcp_protocol_run.v1` binds phase/nonce, observation owner, verifier revision, runtime source revision/lock digest, fixture/config digest and authority class, checkpoint wheel/hash, install and executable identity, cap expectations and required scenario IDs. Env paths `MCP_PROTOCOL_EVIDENCE_ROOT`, `MCP_PROTOCOL_RUN_MANIFEST`, `MCP_PROTOCOL_WHEEL`, `MCP_PROTOCOL_WHEEL_SHA256` resolve to matching manifest inputs. Receipt CLI is `scripts/protocol_receipts.py {preflight,verify} --phase WIRE --manifest <abs> --root <abs>`; preflight checks private roots, manifest and retained inputs, verify reads evidence without mutation. Reserve roadmap subcommands for their owning phases.

`wire.json` schema `mcp_protocol_wire.v1` binds nonce, owner/EC IDs, runtime and harness identities, wheel/lock/fixture/config digests, timestamp and elapsed time, normalized executable/import origin and observed child versions/caps/RSS, and ordered cases with evidence kind, protocol, process label, direction, sequence/time, normalized request correlation, method, allowed code/key sets, semantic assertion flags/counters and sanitized digest. Persist fixture labels and digests. Compare raw values in memory. Reject arbitrary strings, secrets, source/query text, personal paths and raw diagnostics. Use private 0700 directories and 0600 files with exclusive publication and atomic complete writes, reject traversal/symlinks and stale destinations. Parent exports to the absolute receipt path before tearing down the child. For each pytest invocation `tests.mcp_protocol_case_report` projects collection, selected and completed IDs, polarity/outcome and evidence kind to a unique invocation receipt. Bind required node IDs and parameter variants to stable case IDs independently in checked-in expectations; reject missing/deselected/empty, skips, xfails and failures. Preserve comparable future evidence kinds for real installed, development/injected, independent storage and named-client observations; each phase defines its own predicates.

Checker controls individually remove the receipt after child cleanup, substitute Python 3.13 or SDK 1.27, change digest or manifest nonce, delete/stale the wheel, move import origin under checkout, omit a backend cap, replace packaged retry with synthetic evidence, inject an unexpected key/value sentinel, use unsafe output paths or forge a link, and drop/skip required cases. A passing fixture exercises the same validation branches with all bindings intact. Test fixtures use a distinct root and cannot fill the real run's ledger.

### Packaged production observations

- Launch the installed argv `["<retained-venv>/bin/index-it-mcp", "stdio"]` with piped stdin/stdout/stderr from outside both checkouts. Each spawn is one connection with its own boot label and PID. With a configured secret, ordinary handshake authenticates only that child until exit. A well-formed protected call before handshake and after a wrong secret returns the existing correlated `isError=true` tool result with payload code `handshake_required`. Successful ordinary handshake enables protected calls. Respawn with the same secret and ready registry, then demonstrate denial again. Capture expected scopes through independent fixture labels, and compare secrets only in memory.
- In a fresh secret-disabled child, the unsupported discovery offer is the first transmitted frame. Record exact requested-version equality and July membership in the correlated error. Without closing or replacing either pipe, send a corrected discover with a new ID and require the full correlated success on the same boot label/PID. Separately launch a secret-disabled ready child whose first transmitted JSON-RPC frame is the real July `tools/call` with complete modern metadata. Require a real source-matching result before any second send. Record full send counts and ordered normalized method/ID pairs from pipe writes. Checker controls substitute a respawn on retry, prepend discovery to the first-call transcript, and copy auth success to a fresh child's denied call. Each otherwise valid mutation must fail its specific predicate.
- In one additional secret-enabled child capture exactly three ordered `server/discover` then `tools/list` pairs. Witness stage 1 (unauthenticated, unready) with protected denial and independent registry/resolver read of the registered unindexed fixture. Witness stage 2 (authenticated, unready) with successful ordinary handshake followed by a protected query returning `index_unavailable` and a fresh resolver read. Run real reindex, then witness stage 3 (authenticated, ready) with a fresh published-generation resolver read and a protected source-matching hit. Bracket each pair with the applicable witnesses and bind their IDs to that pair. Compare both full result shapes, package, versions/capabilities and ordered catalog for each pair against frozen expectations. Drop the middle pair while preserving the other pairs and witnesses and require checker rejection.

### Legacy frame inventory

For each of the four legacy case IDs use a fresh actual SDK server connection. Inventory `initialize`, `tools/list`, ordinary `tools/call`, task-augmented create (or its observed refusal), `tasks/get`, `tasks/list`, `tasks/result`, and `tasks/cancel`. Retain offered and negotiated revision, normalized request/reply IDs, method and variant, sorted serialized key sets and explicit-null keys by object path before SDK coercion. Cover outer envelope, result/error/data, capabilities, tool entries including `execution`, task/related-task objects, content items and structured payload. An expected missing member is absent from the key set; present null has both membership and a null marker. Pin exact expected sets independently from the locked constructions and fixture variants. Fail unexpected keys before persistence. Decode actual `content[0].text` with the pre-structured reader, compare decoded list/object to an independently expected fixture value, and persist equality plus digest. Preserve observed absence, refusal and key differences per era. Controls remove a revision, swap correlation IDs, turn an explicit null into absence and alter decoded meaning.

### Provision once, replay separately

After SL-2 runtime changes, set absolute `MCP_PROTOCOL_SOURCE` to the clean runtime checkout, `MCP_PROTOCOL_SOURCE_REV` to its independently selected Git revision, and `MCP_PROTOCOL_INSTALL_ROOT` to a new owner-private artifact directory. From the verifier checkout, set MCP_PROTOCOL_VERIFIER_PYTHON to the absolute venv interpreter path in the already lock-synced verifier environment (retain the venv path even when it is a symlink). Use this same interpreter for both commands. After build admission, run:

```bash
timeout --signal=TERM --kill-after=30s 20m "${MCP_PROTOCOL_VERIFIER_PYTHON:?}" scripts/release_smoke.py --protocol-provision --source-checkout "$MCP_PROTOCOL_SOURCE" --source-revision "$MCP_PROTOCOL_SOURCE_REV" --install-root "$MCP_PROTOCOL_INSTALL_ROOT"
```

SL-1 will implement this entrypoint. Check clean checkout/HEAD, run `uv lock --check` there, hash its `uv.lock`, run existing wheel build and source validation against that checkout, then install staged digest-checked bytes into the retained venv using constraints exported from that lock. Verify the resolved install and publish an immutable private install record with wheel/lock digests, source revision, executable and venv. Bind installed project files to the staged wheel's RECORD and record resolved dependencies. Record the admitted job exit and drain before releasing admission. Replay preflight hashes the wheel again and validates the retained install against the independently supplied run manifest. Repeat provisioning only for a distinct claimed runtime identity.

For SL-1 standalone verification export `MCP_PROTOCOL_WHEEL` and `MCP_PROTOCOL_WHEEL_SHA256` from the retained record, plus the install root above. Allocate a new 0700 `MCP_PROTOCOL_EVIDENCE_ROOT` and an independent `MCP_PROTOCOL_RUN_MANIFEST` for it. Run from the verifier checkout:

```bash
timeout --signal=TERM --kill-after=15s 5m "${MCP_PROTOCOL_VERIFIER_PYTHON:?}" scripts/release_smoke.py --wheel --wheel-path "$MCP_PROTOCOL_WHEEL" --wheel-sha256 "$MCP_PROTOCOL_WHEEL_SHA256" --install-root "$MCP_PROTOCOL_INSTALL_ROOT" --protocol-only --wire-receipt "$MCP_PROTOCOL_EVIDENCE_ROOT/wire.json"
```

This is the producer-only gate. It validates its manifest inputs, stages the probe helper outside the verifier checkout and launches that helper with the retained venv interpreter. It produces and asserts its own packaged cases, with zero pytest, build, dependency resolution or integrated verifier calls. The integrated driver invokes the same replay after the serial development and docs selectors, then runs receipt tests and read-only verify. Use a different fresh nonce/root for every standalone replay and each integrated invocation. Fixtures and receipt destinations are created exclusively.

SL-2 freezes and supplies a private, opt-in stderr startup witness emitted inside the actual serving PID, including resolved `sys.executable`, prefix, module files for `mcp_server`, `mcp`, `mcp_types`, project/SDK distribution versions, and applied worker/memory limits read from the initialized manager. The parent binds it to the launched PID and validates it before writing frame one. The probe child likewise reports its own imports and effective settings through its private control channel. Compare paths in memory against admitted roots and persist normalized origins only. Exercise actual launches with a wrong interpreter and with one cap unset from a clean backend environment. Require startup witness validation failure before frame one, even if the parent carries the expected cap.

### Shared outcomes frozen by SL-0

Freeze `case_id`, `phase`, `evidence_kind`, `protocol`, `operation`, `mode`, `outcome`, `envelope`, `commit_count`, and linked witness IDs. Classify the serialized reply by operation and result shape. Use `rpc_error` for protocol errors and record their safe code. Use `tool_result` for call-tool payloads and record `isError`, text shape and structured presence only on that variant. Use `rpc_result` for successful non-tool replies, including task creation, listing and cancellation, recording allowlisted result keys. Include a successful `tasks/list` fixture with its `tasks` key and a negative fixture that labels the identical reply `tool_result`; the checker must reject the latter. Modes are `sync`, `task`, and `task_result`. Reserve kind literals `packaged_stdio`, `development_wire`, `synthetic_peer`, `injected_handler`, `independent_storage`, `named_client`, `pmcp_consumer`, `checker_control`, and `documentation`. Each case declares required kinds, including separate PMCP local/forwarded attribution and independent storage witness when applicable.

Freeze shared IDs as `<phase>.<operation>.<mode>.<outcome>`, with a separate protocol and fixture variant binding. Operations are the eight catalog names or the actual task/RPC method. TOOLS owns schema and envelope assertions for `hit`, `ready_miss`, `not_found`, `served_stale`, `degraded`, `index_unavailable`, `semantic_not_ready`, `semantic_search_failed`, `invalid_input`, `handshake_required`, `initialization_error`, `dispatch_error`, `unknown_name`, `unknown_method` and `capacity`. Freeze mutation outcomes `success`, `zero_work`, `partial_commit`, `scope_refusal`, `backend_unavailable`, `writer_busy`, `rebuild_in_progress`, `worker_error` and `cancelled`. TOOLS owns their ordinary/schema inventory. TASKS owns their `task_result` observations and links each parity case to the applicable TOOLS sync ID.

Freeze TASKS-specific outcomes `cancel_accepted`, `cancel_late`, `cancel_repeat`, `draining`, `poll_after_settlement`, `waiter_retrieval`, `expired`, `readmitted`, `checkpoint_owner`, `forbidden_mode`, `handshake_required`, `invalid_id`, `invalid_cursor` and `safe_error`. SL-0 enumerates applicability from the roadmap's per-tool and TASKS lists and records reasons for unreachable paths. Later lanes supply phase-specific predicates and receipts. Use `independent_storage` for commit attribution, `pmcp_consumer` for the required actual checkpoint, and `packaged_stdio` for installed reachability. Injected work uses `injected_handler` with the injected components named.

### Harness discovery and safe output

The harness extracts the following independent static checks. The integrated command occurs only in opening `automation.suite_command` so the runner executes it once. At admission invoke `discovery.verification_commands_from_plan`, `discovery.resolve_suite_command_doc` and `discovery.validate_plan_verification_commands_for_intake` from the installed `phase_loop_runtime`. Assert the extracted argv equal the two bullets in order and the resolved nonempty suite argv equal `["bash", "scripts/check_mcp_protocol_phase.sh", "WIRE"]`. Require zero findings. Inspect the runner-stamped argv and suite/log digest and attach the original receipt through `verification_evidence.append_evidence_entry(doc_path, entry)`.

- `git ls-files --error-unmatch pyproject.toml uv.lock`
- `git diff --check`

All focused pytest invocations, including lane table commands, use clean pytest options, serial execution, disabled live logging (`-o log_cli=false`), no coverage/JUnit, and in-memory capture through the SL-0 plugin. Release only allowlisted diagnostics and case metadata to the outer streams. Protect subprocess stdout/stderr through the same projection before log persistence, including failure and timeout. Inject sentinels in pytest assertion/log output, child stderr and raw frame keys/values. Require the tests to demonstrate each injection site was reached, reject contaminated receipt input, and scan both persisted logs (including the runner log) and JSON artifacts for absence of sentinels on success and failure.

## Execution Notes

Verify July's missing-version and missing-capability first frames on independent fresh development connections. If importing tagged schemas, verify the release-byte digests specified by the roadmap and keep regular verification offline.

README, CHANGELOG and release notes have a no-doc-change decision for WIRE. The dated compatibility and support surfaces carry the observed qualification, and the plan changes neither installation instructions nor release metadata. Existing task, auth and tool outcome tests remain companion regression coverage for later phases. Dependency inputs and generated SDK files are read-only.

Before each run check headroom (memory available/swap, load/cores, PSI and effective cgroup CPU/memory/current). Run focused tests serially. Admit wheel build and locked install under the private project lock and cross-user admission on a shared host, or use authorized CI; recheck headroom after admission. Track owner, host, command, job/PID, private log and completion through child exit. Apply `MCP_MAX_PLUGIN_WORKERS=2`, `MCP_MAX_MEMORY_MB=512` in both clean environment builders and prove settings in the actual backend and probe children. Limit native/compiler pools to two and provision bounded process tree (2 CPUs/4 GiB planning ceiling). Record effective settings, pressure/evictions, RSS and index quality. Allow 20 minutes per distinct wheel build/install and five minutes per short installed replay. Report longer proof cost and preserve independent failures. On interruption identify the cause, drain children and apply the repository's deliberate retry rule. No PMCP, release, dependency change or external inference is required. For a future SDK cap proposal, run the minimum and isolated candidate serially through middleware signature/registration, startup failure, create/retrieve and both eras.

Outstanding before execution: merged roadmap hash and independent review. Outstanding before acceptance: admitted wheel identity and replay, child caps, all fresh wire/legacy observations and checker controls. Report untested combinations and keep criteria open if any required observation is unavailable.

## Spec Closeout Plan

- schema: `spec_delta_closeout.v1`
- decision: `canonical_spec_update`
- target surfaces: `docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/SUPPORT_MATRIX.md`, `specs/phase-plans-v8.md`
- evidence paths: `wire.json` (relative to private evidence root)
- redaction posture: `metadata_only`
- downstream handling: `none`

Malformed or missing required evidence is a `contract_bug` closeout blocker.

## Acceptance Criteria

- [ ] EC-WIRE-1 — proven by `bash scripts/check_mcp_protocol_phase.sh WIRE`, falsified by wrong origin, wrong result or a sibling resolving ready.
- [ ] EC-WIRE-2 — proven by `bash scripts/check_mcp_protocol_phase.sh WIRE`, falsified by the first-frame SDK route reaching tool dispatch on missing metadata or synthetic evidence replacing packaged retry.
- [ ] EC-WIRE-3 — proven by `bash scripts/check_mcp_protocol_phase.sh WIRE`, falsified by serialized catalog drift, an unexpected server request, or changed synchronous mutation behavior.
- [ ] EC-WIRE-4 — proven by `bash scripts/check_mcp_protocol_phase.sh WIRE`, falsified by missing era/key inventory, failed text decoding or a changed dependency boundary.
- [ ] EC-WIRE-5 — proven by `bash scripts/check_mcp_protocol_phase.sh WIRE`, falsified by child launch with the cap omitted or by wrong wheel, import origin or receipt loss.
- [ ] EC-WIRE-6 — proven by `bash scripts/check_mcp_protocol_phase.sh WIRE`, falsified by the production checker accepting an incomplete or misbound ledger.
