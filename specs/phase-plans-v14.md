# Phase roadmap v14 — Code-Index-MCP STDIO interoperability

## Context

**Planning only.** This repository edition ports revision 3 of the 2026-12-01 review roadmap (source SHA-256 `2a23e57e633e807fe44c2f5796280096cd39420980a97c9a0d5893ff1f666433`). Revision 3 made TOOLS a prerequisite for TASKS closeout. The first deliverable is an installed-wheel demonstration of the eight-tool STDIO server across the July and handshake eras. The proposed changes correct structured outcomes, dispatch errors and legacy task settlement. July progress depends on a measured benefit to a named client. All implementation criteria are open.

**Authority.** The checkout inspected was `bcc0f6039aa5bab4e359a2514aaf7be8e815654c`. Recomputing SHA-256 over the bytes of `decisions-r3.md` gave `7572744f2aee0b8fa327dd69ad5dd6b437770e9688f49df343c45c4b3e18631f`. Both `astra-signature-r3.md` and `fable-signature-r3.md` explicitly say SIGN and identify that digest. These are written seat attestations. The signatures accept five decisions and their verification obligations. Their scope ends before runtime qualification. The decision text and attestations are preserved byte-for-byte. Their references to prior review rounds are historical provenance. [Signed decisions](./phase-plans-v14-review/decisions-r3.md) · [Astra](./phase-plans-v14-review/astra-signature-r3.md) · [Fable](./phase-plans-v14-review/fable-signature-r3.md)

Revision 2 revised the frozen first edition (`3cd8d2a7e35950ec6a9af7573f22ddfb50fefd3ccaadc3646e092ced0f10a530`). Each of the three seats requested revision. The review disposition mapped all 17 required findings to revision 2. Only the signed decisions have joint assent. Source observations below are static unless expressly attributed to a prior experiment. Every proposed wire, consumer and storage observation is work for a future authorized executor.

| Signed item | Client outcome | Acceptance owner |
|---|---|---|
| D1 · dual-era STDIO | An installed server answers a first July call and also serves initialized clients. Discovery and list caches have explicit boundaries. | WIRE, then CLAIMS |
| D2 · tool contract | A client can validate every structured result it actually receives, distinguish dispatch errors from domain outcomes and see the possible effects of search and reindex. | TOOLS, with legacy retrieval parity in TASKS |
| D3 · legacy Tasks | An accepted cancel is terminal on the wire. A client can later learn what the writer actually committed or why it failed. | TASKS |
| D4 · synchronous mutations | A cancelled July request goes quiet. The operator can tell what happened to storage. A measured client benefit commits the next phase to progress delivery. | MEASURE → PROGRESS |
| D5 · optional surfaces | July callers keep synchronous operations. A new Tasks, HTTP or subscription design needs a named use case and its own evidence. | WIRE negatives, CLAIMS decision record |

### What v8 already supplies

Read the original `specs/phase-plans-v8.md` with the seven lane plans below. The baseline and evaluation were written for November 2025 and SDK 1.27.0. Subsequent work ported the runtime to SDK 2.x. Historical acceptance, an in-memory wire fixture, an installed binary, and an actual named client answer different questions.

| Existing plan under `plans/` | Present at the inspected baseline | Work this roadmap adds |
|---|---|---|
| `phase-plan-v8-MCPBASE.md` | Eight public names, empty-object calls to `get_status` and `list_plugins`, initialize-era SDK smoke and frozen audit. | WIRE checks both eras on an installed wheel. CLAIMS dates the historical audit. |
| `phase-plan-v8-MCPMETA.md` | Ordered literal catalog, titles, input/output schemas, four hints, optional legacy task metadata on two tools. | WIRE checks whole result envelopes and order across state changes. TOOLS traces and corrects hints. |
| `phase-plan-v8-MCPSTRUCT.md` | Object `structuredContent`, legacy JSON text, error flag and application-specific refusals. | TOOLS validates actual serialized output for every tool and reachable shared handler path. |
| `phase-plan-v8-MCPTASKS.md` | Scoped `reindex` and `write_summaries` support legacy tasks. A bounded process-local registry, checkpoints and an SDK 2.x middleware shim now implement them. | TASKS corrects terminal publication, result retrieval, failure mapping and gate coverage. July core has no such legacy surface. |
| `phase-plan-v8-MCPTRANSPORT.md` | STDIO serves MCP. The transport decision reserves FastAPI for admin/debug HTTP. | Keep that decision. A remote consumer and a distinct authorized transport design would reopen it. |
| `phase-plan-v8-MCPAUTH.md` | Optional local `HandshakeGate` and separate FastAPI JWT authentication. | TASKS checks all four separately registered RPCs with the local secret configured. |
| `phase-plan-v8-MCPEVAL.md` | Prompt pack, SDK initialize/list/query smoke, raw legacy task polling and linked-worktree refusal. Installed release smoke also exercises real legacy queries. | WIRE adds fresh July package coverage. TOOLS and MEASURE require actual PMCP and actual July-client observations for their respective claims. |

## First Working Outcome

A user can launch the installed wheel on a disposable registered repository and retrieve the expected source location with July `symbol_lookup` and the expected lexical hit with `search_code`. A separate initialized session reaches the same repository. The recorded frames identify the revision, package and result shape. **EC-WIRE-1** carries this outcome. At this point the catalog defects and task races are still open, and the package probe establishes no vendor UI behavior.

## Architecture North Star

The SDK owns framing, request metadata, revision-specific serialization and per-request dispatch. `stdio_runner` owns the catalog, local gate and distinction between protocol errors and tool results. Handlers own domain outcomes and use the existing repository resolver and writer fences. The legacy task adapter wraps those outcomes in a process-local lifecycle. A request ID, a progress token, a legacy task ID and a repository generation each have a separate lifetime. Only the storage writer can establish what committed.

### Dated requirements used in review

| Authority | What governs implementation |
|---|---|
| July 28, 2026 core, tagged schema | Server discovery is mandatory. Clients can start with a normal request. Version and client capabilities travel per request. Unsupported versions carry `-32022`, requested and supported versions. Complete discovery and list results require `ttlMs` and `cacheScope`. Zero and private are project policy. Test identity when supplied and this server’s package identity. Optional client identity and discovery instructions are not prerequisites. [Versioning](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/2026-07-28/docs/specification/2026-07-28/basic/versioning.mdx) · [Tagged schema](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/2026-07-28/schema/2026-07-28/schema.json) |
| July and November tool specifications | Servers MUST conform when emitting structured results for declared output schemas. Validation by clients is recommended. Both tool specs illustrate `-32602` for an unknown tool. This project selects that interoperability convention. An unknown RPC method uses JSON-RPC Method not found. Clients treat annotations as untrusted descriptions of possible effects. [July tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools) · [November tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) |
| November 25, 2025 experimental core Tasks | With task support enabled, accepted cancellation must publish sticky terminal state before replying. Result retrieval must reproduce the underlying outcome. Invalid IDs, invalid list cursors and terminal cancel use `-32602`. Attempting a safe stop and rejecting forbidden task mode with `-32601` are recommendations adopted here. [Dated Tasks contract](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/2025-11-25/docs/specification/2025-11-25/basic/utilities/tasks.mdx) |
| July STDIO, cancellation and progress | Only protocol frames may reach stdout. A July server must never send a JSON-RPC request there. A client cancels by request ID. Further messages for that request are prohibited. Stopping work as soon as practical is recommended. Emission of progress and client timeout extension are optional. Emitted progress must increase and use an active supplied token. [STDIO](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/2026-07-28/docs/specification/2026-07-28/basic/transports/stdio.mdx) · [Cancellation](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/cancellation) · [Progress](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/progress) |

## Assumptions

- Use Python ≥3.14 and the locked `mcp` and `mcp-types` 2.3.0 for the baseline. `pyproject.toml` allows `mcp>=2.2,<2.4`. Record the interpreter and imported distribution versions from the process under test. An existing source-tree virtual environment might have a different lock.
- One privately spawned STDIO process serves one trusted client. A configured secret authenticates that process. The admin JWT surface has a different trust model.
- The named PMCP and July-client runs require an accessible, authorized local installation. The executor establishes this separately for each client. Missing access holds only the affected consumer verdict. A raw client can establish a wire result.
- Proposed run limits and receipt names below are planning choices. Only the owner can expand authority or spend. The evidence lead may select an already-authorized alternative named client before collection. Record the change and its effect on the claim.

### Pinned external inputs

For any imported protocol fixtures, bind the raw upstream release-tag schema bytes. This review recomputed SHA-256 `ef70b61f99b6d2e5e3b46863822eab08dff6a45bedc7a08914e0e5b133f40203` for July and `1ffe4c5577974012f5fa02af14ea88df4b7146679df1abaaad497c8d9230ca8a` for November. Verify the downloaded bytes during fixture preparation and keep normal verification offline. The July schema served from a moving main branch may include later errata. [July release schema](https://raw.githubusercontent.com/modelcontextprotocol/modelcontextprotocol/2026-07-28/schema/2026-07-28/schema.json) · [November release schema](https://raw.githubusercontent.com/modelcontextprotocol/modelcontextprotocol/2025-11-25/schema/2025-11-25/schema.json)

## Non-Goals

The owner’s independent Neon/Fable/Astra panel rechecks this edition before any implementation instruction. Release preparation, dispatch, production configuration changes, live inference and fleet qualification require separate authority. Issue **#107 sampler recovery** and **chunker 8 qualification** remain independent workstreams with their own evidence and cutover decisions. A #107 restart rehearsal cannot establish task-handle recovery. A prepared grammar cache in a protocol fixture cannot qualify chunker 8 offline first use, non-root behavior or v7 migration.

## Cross-Cutting Principles

- Preserve the tool names, input contracts, legacy text forms and readiness semantics. `index_unavailable` retains `safe_fallback: "native_search"`. Preserve the guarded #145 exception for an explicitly identified published generation during a live rebuild. Never convert a refusal into a ready miss.
- Scope evidence to the exact runtime, revision, client, repository and operation observed. Raw-frame inspection, client-side observation and independently read persisted state are distinct evidence sources. A support-matrix row, a fake client identity, a mock callback or a schema example cannot stand in for any required real-client or writer run.
- Observe full-duplex traffic transiently and persist an allowlisted projection only. Evidence owners compare raw values in memory before redaction. Normalize sensitive identifiers consistently within the exchange. Receipt validation, provenance, child limits and budget rules in Execution Notes apply to every phase.

## Top Interface-Freeze Gates

- IF-0-WIRE-1 — Installed dual-era exchange, per-revision envelope and stable catalog order.
- IF-0-WIRE-2 — Reusable outcome/fixture inventory and receipt validator interface for independent implementation lanes.
- IF-0-TOOLS-1 — Serialized output schemas, ordinary envelope and effects inventory.
- IF-0-TOOLS-2 — Unknown-tool dispatch landing evidence for the real PMCP configuration.
- IF-0-TASKS-1 — Published task state, independent worker settlement and correlated retrieval.
- IF-0-MEASURE-1 — July cancellation/storage observations and the evidence-based decision for one client/repository pair.
- IF-0-PROGRESS-1 — Disposition for the measured pair and, when adopted, the delivered token-scoped progress contract.
- IF-0-CLAIMS-1 — Dated compatibility claims, outstanding evidence and product reopening conditions.

## Phases

### Phase 1 — Prove dual-era operation from the installed wheel (WIRE)

**Objective**

Freeze client-visible fields at the current lock and identify which observations can be carried forward from v8. Correct present-tense documentation as soon as the evidence supports it.

**Exit criteria**

- [ ] EC-WIRE-1 — A newly built, locked wheel runs outside the checkout with an isolated home, registry and allowed root, using its own `mcp-index stdio` or `index-it-mcp stdio` executable. Record wheel digest, executable/import location, package and SDK versions. On a disposable registered default branch, observe real July discovery, symbol definition and lexical hit, a ready miss, and a linked sibling’s fail-closed response. A fresh November process completes `initialize`, `notifications/initialized`, lists tools and returns a real hit. No fixture replaces `call_tool`, seeds the answer for the installed writer, or adds the checkout to `PYTHONPATH`.
- [ ] EC-WIRE-2 — On the installed EC-WIRE-1 executable, send a first modern request with an unsupported string version and capabilities. Correlate `-32022`, exact `data.requested` and a `data.supported` containing July. Retry successfully on the same modern connection. In another fresh installed process an ordinary first July `tools/call` works without discovery. Persist these observations in `wire.json`. Fast cases cover fresh opening `server/discover` with version present and missing capabilities (`-32602`), opening discovery without the version key (legacy route, `-32601`), and missing required metadata on `tools/call` after selecting modern (`-32602`, zero tool dispatch). Keep legacy initialize with an unknown offer. Exercise client-side initialize fallback against a controlled legacy/slow peer on a non-modern reply or timeout, and modern retry on a recognized version error. Label synthetic-peer results separately.
- [ ] EC-WIRE-3 — Inspect the entire serialized `result` of each complete July `server/discover` and `tools/list`: `resultType="complete"`, integer `ttlMs=0`, `cacheScope="private"`. Pin advertised versions/capabilities, package identity, and literal tool order before/after local handshake and before/after a repository becomes ready. Assert absence of legacy Tasks capabilities, per-tool `execution` and the July Tasks extension. A normal undeclared mutation runs synchronously, including when an obsolete legacy task field is presented under the existing compatibility behavior. All captured stdout frames parse, diagnostics go to stderr, and no July server-originated request appears. Keep malformed-line recovery.
- [ ] EC-WIRE-4 — Capture serialized `initialize`, `tools/list`, ordinary call and legacy task-method behavior for **2024-11-05, 2025-03-26, 2025-06-18 and 2025-11-25**. Record actual keys. The pinned methods map uses the November model for the four handshake revisions. Earlier clients must be able to decode the JSON text even when the SDK emits extra fields. In November only the two mutations advertise optional task mode. Label any earlier exposure as project compatibility and record observed differences. Correct the runner’s historical Tasks docstring and date the v8 audit/evaluation. Keep the pin and cap. A future proposed cap change requires an isolated candidate/minimum-version run of the middleware signature/registration, startup failure path, task creation/retrieval and both wire eras before widening.
- [ ] EC-WIRE-5 — Build and retain a baseline wheel once, in an owner-private artifact directory. Hash its bytes, check source identity against the matching checkout, install those bytes with locked dependencies and prove executable/import origin outside the tree. Repeat per distinct candidate whose behavior is claimed. The development SDK smoke uses the locked runner’s `sys.executable` or an explicit equivalent with child version/import assertions, including Python ≥3.14 and both MCP distributions at 2.3.0. A retained backend for PMCP or a reinstallation must identify the same wheel digest. The installed smoke exports `wire.json` past temp teardown and verifies effective caps in the child. Reject wrong interpreter, stale/missing wheel, mismatched manifest, ambient source import, omitted cap and missing receipt.
- [ ] EC-WIRE-6 — Freeze the case IDs, expected evidence kinds and phase-owned outcomes defined here, plus the interface for the phase runner and receipt checker in Verification. Ship WIRE’s implementation and failing-control fixtures for its checker. These shared definitions let TOOLS and TASKS build their tests independently. Each subsequent phase implements its own producers and validator assertions before claiming its gate.

**Scope notes**

Lane A owns the installed probe, wheel provisioning and persistent evidence export. Reuse `scripts/release_smoke.py` wheel staging/source validation (`--wheel-path`, `--wheel-sha256`) from the corresponding checkout and locked install logic. The existing `--wheel` path also rehearses shutdown and deletes its temp directory. Add a short protocol-only mode or callable beside it, keep the retained wheel/venv in the private parent directory, and pass the absolute receipt destination explicitly to the parent-side writer. Apply only the required child settings at both environment builders. The existing full release smoke remains a separate release gate. Normal setup must index the fixture via the production entrypoint. A light handler fixture may use `tests/fixtures/multi_repo.py`. Lane B owns the development smoke, malformed/era tests and shared case-manifest interface. Its checkout imports belong only in the development smoke. For a future dependency change, run the minimum and proposed minors serially, including middleware failure on an incompatible shape. [Wheel staging and environment](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/scripts/release_smoke.py#L199) · [Installed probe](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/scripts/installed_runtime_smoke.py#L32) · [First-frame routing](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/runner.py#L504)

**Non-goals**

Vendor certification, new cache TTLs and an SDK upgrade are outside this phase.

**Key files**

- `mcp_server/cli/stdio_runner.py` — `_build_server`, `_initialization_options`, `_on_list_tools`, `_stdio_input`.
- `mcp_server/cli/task_runtime.py` — `supports_tasks`, `ensure_middleware_contract`; `pyproject.toml` and `uv.lock` establish the dependency boundary.
- `scripts/installed_runtime_smoke.py`, `scripts/release_smoke.py`, `tests/test_mcp2_stdio_wire.py`, `tests/smoke/test_mcpeval_sdk_surface.py`.
- `specs/phase-plans-v8.md`, `docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/SUPPORT_MATRIX.md`.
- Proposed `scripts/check_mcp_protocol_phase.sh`, `scripts/protocol_receipts.py`, `tests/mcp_protocol_case_report.py`, `tests/test_mcp_protocol_receipts.py` (phase-scoped proof harness, implemented incrementally).

**Depends on**

- (none)

**Produces**

- IF-0-WIRE-1
- IF-0-WIRE-2

**Spec closeout policy**

- schema: spec_delta_closeout.v1 · decision: canonical_spec_update · targets: the two MCP status docs and support matrix above, historical pointer for v8 · evidence: `wire.json` · redaction_posture: metadata_only · malformed evidence: blocker_class=contract_bug.

### Phase 2 — Validate tool results and correct dispatch errors (TOOLS)

**Objective**

Publish schemas that describe the payloads users already receive. Return actionable domain outcomes through the tool interface and safe protocol errors at dispatch. Show operators when a query can cause a write or provider call.

**Exit criteria**

- [ ] EC-TOOLS-1 — Drive actual November and July list/call serialization. Derive the set of tools with `outputSchema` from the listed catalog, fail on an uncovered name, and execute a branch inventory for each. Validate each emitted `structuredContent` against that tool’s listed schema with Draft 2020-12, with exactly one matching branch for each `oneOf`. Assert `isError`, JSON text and legacy list wrapping independently. For pre-structured revisions decode `content[0].text` and compare the actual legacy list/object. Field absence requires evidence for that revision. TOOLS exercises ordinary returns and defines the schema contract for the known task shapes. TASKS proves final retrieval. Preserve the existing text-only invalid-input result where no structured value was emitted. Iterate every reachable shared-error path, including search and plugin listing. Record why a producer is unreachable for any excluded tool. No all-accepting object branch.
- [ ] EC-TOOLS-2 — Both `semantic_not_ready` and `semantic_search_failed` validate only as refusals. Keep `results: []`, semantic profile/source, reason/remediation and error flag. On the search success branch exclude exactly those two values when `code` is present. Test a legitimate result carrying a different code and a result with no code. Check real lexical/semantic hit paths, ready empty miss, degraded coverage, unavailable index and served stale generation with the original metadata. Validate generic `Tool execution failed: <name>` with its safe details and tool name. Check malformed or contradictory shapes fail.
- [ ] EC-TOOLS-3 — Before any affected protocol-error landing capture the actual PMCP baseline, then the TOOLS candidate. On both eras a well-formed authenticated unknown name yields JSON-RPC `-32602` with `error.data.available_tools` equal to the ordered public names. An unknown RPC method yields `-32601`. At the two `tools/call` exception boundaries only the deliberate authenticated unknown-name error may newly escape in TOOLS. The full-capacity refusal stays a text-only `isError=true` with the existing “retry after one finishes” guidance, no structured value and no outer error. Ordinary argument, provider and readiness refusals remain tool results. Test an arbitrary exception and an unrelated MCPError with the same numeric code. Keep the safe public cause and remove raw input/path/secret from all message, data, text, structured and task status fields. TASKS owns the forbidden-mode wire change.
- [ ] EC-TOOLS-4 — Pin four truthful, configuration-stable hints with reasons for each catalog name. Separately record packaged fresh-entrypoint reachability, conditional handler capabilities, derived writes, and possible egress. With a ready registered fixture, allowed local provider, eligible unfilled chunks and no monkeypatch of package globals, exercise search, explicit summaries, sample with persistence and cold `get_status`. Record backend availability, real request/task admission, local provider calls, committed row changes and semantic-resource initialization where applicable. Include configured reindex semantic/embedding and status lease/Qdrant effects. Search can enqueue up to five eligible chunks when its writer and store exist. Record precisely which prerequisites the packaged configuration actually meets.
- [ ] EC-TOOLS-5 — For structurally valid tool calls apply the local auth guard before catalog-specific validation or service side effects. Public discovery/list and ordinary handshake keep their existing semantics. After authorization resolve unknown names before lazy initialization or store access. Inject setup failure and count setup/dispatch calls to prove ordering. Unauthenticated known-invalid and unknown names receive the same existing handshake-required tool envelope. Authenticated known-invalid arguments receive their actionable text-only validation error without echoing values. TASKS inserts its forbidden-mode check before a task-augmented handshake can verify a secret.

**Scope notes**

At baseline the semantic refusals match both the `results` success branch and the semantic refusal branch. The research reproduced this with Draft 2020-12. The shared dispatcher catch emits a structured failure for search and plugin listing. An unknown tool currently becomes a tool payload, and the outer handler turns even an `MCPError` into `_tool_error_result(str(exc))`. Those are concrete regressions to expose on the wire. The effect on a particular client remains to be measured.

Lane A owns the literal catalog and the result converter. Lane B owns outcome fixtures and PMCP before/after capture. One integrator edits `stdio_runner.py` for both schema and dispatch work. Use the shared WIRE case manifest. Land schema, sanitization and effects work independently of the PMCP-gated unknown-name change. Enumerate emitted shapes at the shared gate, initialization failure, per-tool handler, generic dispatch exception and empty-response fallback. For internal failure injection, trigger the failure below the normal dispatcher so the shared converter and SDK still run. `handshake` returns before the shared dispatch block. Preserve this reachability distinction. July/November protocol faults have no tool schema to validate.

| Tool from the ordered catalog | Minimum fixtures for the outcome inventory, plus every reachable common path |
|---|---|
| `symbol_lookup` | Real definition, ready `not_found`, invalid scope/path, index unavailable, served-stale/degraded cases where reachable. |
| `search_code` | Whitespace-only invalid query (`error` and safe `details`), lexical list text vs object structured output, hit/miss, both semantic refusal codes, successful semantic results using a local deterministic provider fixture, stale/non-ready and both success-branch discriminators. |
| `get_status` | Empty args, ready/unready repository collection and initialization failure. |
| `list_plugins` | Empty args, full availability/counts and real dispatch with an induced plugin availability failure. |
| `reindex` | File, scoped directory merge, staged full success, unchanged/failed/invalid path, conflicting scope, missing/full-rebuild-required, whole-repo legacy `task_scope_unsupported`, `path_outside_selected_repository`, nullable file `error` and cancelled task shapes (final retrieval in TASKS). |
| `write_summaries` | Success including no new writes, unavailable backend, readiness/SQLite refusals, `writer_busy` and `rebuild_in_progress` with zero/positive committed counts, zero-write sync `persisted:true` and task `persisted:false`, plus cancellation shapes (final retrieval in TASKS). |
| `summarize_sample` | Requested paths and conflicting scope, sample with persistence disabled/enabled, backend unavailable, path/readiness refusal, busy/rebuild during persistence. |
| `handshake` | Right secret, wrong secret, disabled gate and invalid/missing arguments. A secret must never appear in a captured response. |

For conservative static hints, start with `readOnlyHint=false` and `idempotentHint=false` wherever enqueue or derived mutation can occur, and `openWorldHint=true` where a supported configuration reaches a provider. Determine `destructiveHint` against actual replacement/deletion of derived state. A stronger claim needs an enforceable invariant and a test. Keep read-only local tools accurately described. Suppressing search warmup, moving it to explicit maintenance, or adopting configuration-specific metadata to reduce prompts is a separate owner tradeoff. No product decision is required to tell the truth about existing behavior.

**Reachability decision.** In the inspected stateless startup, `_serve` sets the dispatcher and per-repo store registry. `call_tool` skips initialization once the dispatcher is set, and constructing the lazy writer still depends on module-level `sqlite_store`. The summary handlers can refuse early, even with a local provider. Use separate fixtures with explicit resolved repo context, real SQLite store, generation fence, writer and permitted local provider to qualify the underlying path in TASKS/MEASURE. Each receipt declares these injections. If the installed operation refuses, publish that limitation. The TOOLS maintainer owns any separately approved per-repo wiring prerequisite for a packaged summary-success claim, with two-repo/generation isolation and egress checks before claiming it. No such new capability is needed for a truthful refusal or fixture evidence. Enabling currently unreachable automatic search writes needs an owner decision even if repairing explicit summaries shares code. Trace status before assigning read-only/open-world hints, including first-use generation-directory creation and configured Qdrant contact, using disposable local endpoints as needed. [Startup and lazy writer](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/mcp_server/cli/stdio_runner.py#L1549) · [Summary admission](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/mcp_server/cli/tool_handlers.py#L1593) · [Cold status](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/mcp_server/cli/tool_handlers.py#L948) · [Semantic registry](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/mcp_server/utils/semantic_indexer_registry.py#L128)

**Non-goals**

Changing search ranking, disabling warming, enabling providers and exposing new tool names are outside this repair.

**Key files**

- `mcp_server/cli/stdio_runner.py` — `_build_tool_list`, `_SEMANTIC_REFUSAL_SCHEMA`, `_payload_is_error`, `_to_call_tool_result`, `call_tool`, `_make_call_tool_handler`.
- `mcp_server/cli/tool_handlers.py` — the seven `handle_*` functions; `mcp_server/cli/handshake.py::HandshakeGate`; `mcp_server/indexing/summarization.py::LazyChunkWriter`.
- `tests/docs/test_mcpmeta_tool_metadata_contract.py`, `tests/docs/test_mcpstruct_call_tool_contract.py`, `tests/test_issue_145_serve_during_rebuild.py`; proposed `tests/test_mcp_tool_output_matrix.py` and `tests/smoke/test_mcp_pmcp_consumer.py`.
- `scripts/v13_pmcp_pilot.py` — reuse local provision/catalog/invoke patterns in a bounded disposable client probe. Keep pilot and operational allowances separate.

**Depends on**

- WIRE

**Produces**

- IF-0-TOOLS-1
- IF-0-TOOLS-2

**Spec closeout policy**

- schema: spec_delta_closeout.v1 · decision: canonical_spec_update · targets: tool descriptions and compatibility evaluation · evidence: `tool-outcomes.json`, `pmcp-before.json`, `pmcp-after-tools.json` · redaction_posture: metadata_only · malformed evidence: blocker_class=contract_bug.

### Phase 3 — Settle legacy task outcomes safely (TASKS)

**Objective**

Make `tasks/cancel`, polling and result retrieval agree when the caller and a real writer race. Use the same runtime behavior wherever the older handshake revisions expose it.

**Exit criteria**

- [ ] EC-TASKS-1 — With a worker held inside a real write operation, the first accepted cancel atomically sets the cancellation request and public terminal `cancelled` before its successful cancel reply (the response itself reports `status="cancelled"`). A following `get` sees it. Progress, late success or late failure cannot overwrite it. A message identifies pending writer settlement without asserting rollback. When completion wins first, the existing completed/failed outcome survives and cancel returns `-32602`. Exercise repeat cancel and both event orders with explicit barriers. Separate public `lastUpdatedAt` from internal settlement time. Rejected, repeated and late cancels cannot consume a second slot, change terminal status or replace the settled result. A terminal status/progress notification must agree with the state seen by a subsequent get.
- [ ] EC-TASKS-2 — Track public status, worker ownership and immutable settled outcome independently. Retain the admission charge, record and active writer’s actual critical-section lock through its safe exit. A requested stop never rolls back committed work. Two parked `tasks/result` waiters (including one first requesting after cancel) remain blocked during drain and wake with the same settled outcome. Also run a *no-waiter* case. Under capacity pressure advance a controlled clock beyond the full effective TTL between cancel and worker exit. A polling-only client’s first result request after exit still succeeds. Start local result-expiry and minimum retrieval-floor clocks at settlement/worker exit, protect parked and woken readers, and demonstrate later expiry/eviction and new admission. November’s wire `ttl` is the negotiated lifetime from creation before deletion is permitted. Our additional retention is a bounded process-local policy. Verify the advertised TTL/createdAt stay stable, admission respects the retention floor and worker exit cannot release another owner’s slot.
- [ ] EC-TASKS-3 — Reuse the TOOLS matrix on actual serialized `tasks/result` with equivalent fresh initial state for sync/task parity. Compare meaning, applicable commit counts, text semantics, structured schema and error flag. Preserve successful file reindex `error:null`, cancelled file `merge_note` with nullable counts, cancelled unpublished directory `mutation_performed:false`, and the zero-work summary’s distinct sync `persisted:true` / task `persisted:false`. A present null error on a successful file result cannot imply failure. A tool failure yields a successful RPC containing `isError=true` and related-task metadata. Failed work sets a sanitized `failed` status unless cancellation won. Cover success, zero, partial commit, writer_busy/rebuild_in_progress, worker exception and a cancel-wins-then-busy/rebuild. Preserve the real refusal and the request’s actual committed count, even if another writer filled identical chunks. Verify with independently observed transactions on distinguishable commits and fresh reads of the published database/generation. Generated summaries and aggregate row growth cannot establish attribution. Test both commit-before-cancel and safe commit-during-drain.
- [ ] EC-TASKS-4 — On authenticated November calls use `-32602` for nonexistent task IDs on get/result/cancel, invalid list cursor and already terminal cancel. Check valid/empty pagination, synchronous reindex/summary, whole-repo legacy task domain refusal, and capacity’s unchanged text-only tool failure. TASKS first adds the deliberate forbidden-augmentation `-32601` to the TOOLS exception allowlist. Exercise otherwise valid task calls to **symbol_lookup, search_code, get_status, list_plugins, summarize_sample and handshake**. A fresh secret-enabled process must reject a task-augmented handshake with a valid secret before verification, leave protected calls denied, and accept a later ordinary handshake. For the other five use ordinary auth first, then check mode before any handler/setup effects. Preserve SDK envelope validation for malformed RPCs. Exercise raw wire plus the after-tasks PMCP checkpoint.
- [ ] EC-TASKS-5 — For well-formed task RPCs resolve method availability by revision first, then check the process’s configured handshake gate, then read/iterate/mutate the registry. July without a supported Tasks extension gets `-32601` even before auth. Initialized November before auth, including after a wrong secret, returns the same correlated JSON-RPC error on get/list/result/cancel: `{"code":-32600,"message":"Handshake required","data":{"code":"handshake_required"}}`. This is a project choice for an invalid session state. Use identical denial for known/unknown IDs and valid/invalid cursors. Preseed a counted registry, assert **zero** touches on denied calls, also exercise empty list and prove valid post-handshake calls reach it. Pass the same fresh gate or predicate from `_serve` into the runtime and fixtures. Verify secret-disabled behavior, fresh process reset, public discovery/list, and continued separation from FastAPI JWT. No prior disclosure was demonstrated.
- [ ] EC-TASKS-6 — A successful retrieval, including a tool-level failure, merges `result._meta["io.modelcontextprotocol/related-task"].taskId` while preserving other result metadata. A genuine safe underlying protocol failure returns a standard JSON-RPC error with the **retrieval RPC’s id** and exactly the original safe error code/message/data as serialized by the ordinary path. Prove routing with two tasks, interleaved retrievals, distinct retrieval IDs and conflicting presented metadata. `params.taskId` is authoritative. Give distinct tasks the same tool name but distinct safe outcomes to detect cross-task mixups. Compare original and retrieved error objects for object, scalar (including false/zero/string), array and absent data. When testing null, compare the actual ordinary wire form, including member presence. Validate the raw frame against tagged November `JSONRPCErrorResponse` and pinned SDK adapters and assert exact keys separately. No added envelope/error metadata or wrapping scalar data. Verify `tasks/get` for the requested task reports failed with a safe status message, or sticky cancelled if cancel won. A metadata-only success fails this criterion.
- [ ] EC-TASKS-7 — Run two real scoped reindexes with distinct paths against the same disposable repo. Hold writer A at a meaningful checkpoint while B waits or is cancelled. Observe the owner’s `.reindex-state` and temp file through initial creation, progress, error/cancel, publication and final save/clear. In a second ordering B becomes owner before A’s delayed finalizer is released. Verify B never replaces A’s checkpoint while waiting and A cannot erase B’s newer one. A valid implementation can serialize the whole checkpoint lifetime under the writer fence or atomically compare ownership on every mutation. Prove final checkpoint content/absence against the active/published generation and scope with an independent reader. If locking makes late cleanup impossible by construction, schedule B at the release boundary and demonstrate that all A writes ended before it acquired ownership.

**Scope notes**

Lane A owns registry state and waiters. Distinguish public task status, active worker ownership and settled result/error. Publish status and outcome transitions under a single synchronization discipline, recheck predicates when woken, and settle once even on error. An unpublished result cannot be inferred from a terminal status. Lane B owns runtime/worker adaptation and the auth/error contract. Apply the revision/authorization/registry precedence in EC-TASKS-5. Hold no registry mutex across worker drain or a parked waiter. Route `TaskContext.complete/fail`, worker-specific finalizers and `TaskRuntime.run_task`’s outer exception through the same settlement rules. Avoid the existing early return on a terminal status skipping result recording. Preserve safe-stop callbacks at file/batch boundaries, and prevent mid-transaction thread abandonment. A reindex owns its scoped writer lock through the operation. Summary providers may yield outside SQLite. Each persist owns the write fence for that transaction only, while task admission covers the entire worker. Retain every lock for its actual critical section. Never release a live writer’s fence because its public status flipped.

Replace the baseline wire assertions that expect completed after accepted cancel, error code 0, a bare `_meta` after failure, and raw exception text. Exercise real scoped reindex and persisted summary batches on a private database. A deterministic local provider may supply the summary text. A stubbed worker suffices to cover scheduler permutations **only in addition to** independent observations of the real writer. Query both the task surface and storage after a late failure, zero work and a positive commit. Failed work without a prior cancel remains failed.

**November error correlation.** The Tasks text requires related-task metadata for the result payload and separately requires reproducing the underlying protocol error. The tagged schema declares `_meta` on result objects. It declares only `code`, `message` and arbitrary optional `data` on `Error`; it defines no error-metadata container. The SDK writes `JSONRPCError(id=request_id,error=ErrorData(...))`. This project correlates the task through the original retrieval request and the error through its ID. A schema that accepts extra properties alone cannot prove preservation. Store an already-safe outcome at the execution boundary. Unexpected exceptions need a sanitized stable failure before storage. [November retrieval and association](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/2025-11-25/docs/specification/2025-11-25/basic/utilities/tasks.mdx#result-retrieval) · [Tagged schema](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/2025-11-25/schema/2025-11-25/schema.json) · [SDK error writer](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/shared/jsonrpc_dispatcher.py#L806)

**Writer fixtures.** The baseline saves the initial shared checkpoint before `run_repository_mutation` and can clear it after that function releases its fence. The summary loop tracks generated and committed counts separately, tests cancellation before surfacing its refusal, and can construct an ordinary result for a refused pass. Drive the real handlers with explicit fixture dependencies per EC-TOOLS-4. Use a yielding provider/inter-batch barrier for wire races. Use a separate process and an external barrier for synchronous SQLite contention; awaiting a wire RPC on the event loop while holding that same loop in a blocking barrier deadlocks. Record zero/positive committed rows from this request, earlier committed batches, distinct concurrent writes to the same keys and lock reacquisition. [Scoped worker](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/mcp_server/cli/task_reindex.py#L154) · [Checkpoint paths](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/mcp_server/indexing/checkpoint.py#L13) · [Summary counters](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/mcp_server/cli/task_write_summaries.py#L149)

**Non-goals**

No new shared-principal service, persistent task store, HTTP authorization, or promises across process restart.

**Key files**

- `mcp_server/storage/mcp_task_registry.py` — `TaskRecord`, `request_cancellation`, `store_result`, `wait_for_update`, `_retained`, `_cleanup_expired`, `_make_room`.
- `mcp_server/cli/task_runtime.py` — `TaskRequest.validate_for_tool`, `TaskContext`, `TaskRuntime.run_task`, `_require_tasks` and four RPC handlers.
- `mcp_server/cli/task_reindex.py::run_reindex_task`, `mcp_server/cli/task_write_summaries.py::run_write_summaries_task` and `summary_write_refusal`; `mcp_server/cli/handshake.py`.
- `tests/test_mcp2_stdio_wire.py`, `tests/test_mcptasks_reindex.py`, `tests/test_mcptasks_write_summaries.py`, `tests/test_mcpauth_stdio_contract.py`, `tests/test_issue_145_serve_during_rebuild.py`.
- `mcp_server/indexing/checkpoint.py`, `mcp_server/core/repo_resolver.py`, `tests/test_mcp_tool_output_matrix.py` (shared outcome inventory).

**Depends on**

- TOOLS

**Produces**

- IF-0-TASKS-1

**Spec closeout policy**

- schema: spec_delta_closeout.v1 · decision: canonical_spec_update · targets: legacy Tasks section of compatibility evaluation and support matrix · evidence: `task-races.json`, `legacy-storage.json`, `pmcp-after-tasks.json` · redaction_posture: metadata_only · malformed evidence: blocker_class=contract_bug.

### Phase 4 — Observe July request cancellation and measure client benefit (MEASURE)

**Objective**

Establish what a cancelled July caller sees, what a writer actually commits, and whether request-scoped progress would help a named operator. The cancellation and storage checks run for every disposition of progress.

**Exit criteria**

- [ ] EC-MEASURE-1 — Use a recording wire client that can receive while a call is pending. Send a July synchronous mutating call with a unique request ID and token. Cancel by request ID when a barrier proves the writer is active. Inspect **every** subsequent frame through writer exit, a successful subsequent ordinary call and process drain. Require silence for the cancelled ID/token, including response, progress and related messages. Send a late cancel after an observed normal completion, also try an unknown ID and a concurrent unrelated call. The earlier response stays valid, unrelated traffic survives, and a later request works on the same session. A sequential helper that discards unmatched frames cannot pass. At baseline record token suppression as **unexercised — no synchronous emitter** unless emission was observed. Still assert the mandatory cancelled-ID silence and session behavior. Once an adapter or emitter is used, apply the non-vacuous pre/post-cancel controls in EC-PROGRESS-1 to it.
- [ ] EC-MEASURE-2 — Use production writer paths on disposable stores for scoped reindex, registered **whole-repository staged** reindex and a persistent summary pass. Synchronize at an actual file transaction, summary batch or staged publish barrier. Capture writer progress before cancel and independent storage evidence afterward. Record the old/new published generation, queryable marker or row counts from a fresh read connection, committed summaries for this call, retained prior data, and evidence that a second process was fenced while the first held the lock and acquired it after exit. Verify zero-commit and already-committed cases. If a safe cooperative stop is introduced, prove the boundary independently, including cancellation on both sides of publish. A transport timeout or a synthetic callback proves none of these properties. For synchronous summaries cancel (i) while the actual batch provider await is pending and (ii) after provider return, before that batch commits, with a yielding test seam as needed. Observe each complete batch wholly present or absent from a fresh connection and distinguish prior committed batches. Contend inside the actual per-batch write fence from another process, then reacquire after release. The provider call does not hold that fence. For whole-repo stage/publish record both sides of publication, even if the original writer drains. Report explicit writer fixtures separately from packaged calls.
- [ ] EC-MEASURE-3 — **By phase exit**, the implementation lead records the installed client name/version, negotiated July request, whether its normal call supplied a token, its default and effective timeout/settings, measured wall time of a completed real full reindex on a named reference repository, and its visible progress and timeout-reset behavior (observed, unchanged or explicitly inapplicable). Record repo identity/revision/size, operation/scope, input/config parity and completion evidence. If the client timed out first, follow the underlying writer to settlement or do a matched control with enough observation time. Retain the client deadline and full writer duration as separate values. Before any expensive run, demonstrate a cheap ordinary call from that actual client negotiating July and show how the recorder and the client’s native status/deadline will be independently observed. Record an unavailable or legacy-only result immediately. A cheap call establishes feasibility only; observe the full mutation’s own token and deadline.
- [ ] EC-MEASURE-4 — Apply the decision table below using actual client-side evidence and record the pair, observations, disposition and implementer. For missing evidence record the exact missing observation, owner and next collection condition. Missing mandatory evidence leaves this gate open. Publish a factual operator note about post-cancel storage effects by operation even if the progress gate stays open. A tokenless client exceeding its effective timeout still triggers the bounded feasibility/outcome probe. For that tokenless timeout case, decline only after observing that this invocation offered no usable token path and neither benefit can be realized. Incomplete evidence, including an inaccessible native UI event stream when needed, stays open.

**Scope notes**

Lane A owns protocol/storage observation. Use production `GitAwareIndexManager.rebuild_repository_index` and `RepositoryRegistry.publish_generation`, with synchronization only around real operations. Reuse `GitAwareIndexManager._rebuild_checkpoint` where applicable, independent read-only DB/registry inspection and a separate contender on `IndexingLockRegistry.acquire`. Take the “before” and “after” from the published generation, never just a staged SQLite file. The summary fixture declares its injected store/context, writer availability, permitted local provider and timing seams. Retain the real SQLite writer and generation fences. Verify actual commits. If the current writer drains after wire cancellation, document the drain and existing lock lifetime. Stop early only at a proved safe boundary.

Lane B owns the named client measurement. Default candidate is an actual installed **Claude Code** that sends July metadata. Default reference is a clean, disposable clone of **Consiliency/Code-Index-MCP** on its registered default branch at the inspected revision (verify branch, commit, registry and starting generation) with private registry/index and current locked parser stack. Record the client’s real version at collection. Use `reindex(repository=<registered name>)` with a whole-repo selector, offline lexical configuration and matching starting state on repeats. Capture token presence and timestamps at a transparent local STDIO recorder. Observe the client’s own visible status/event output and actual timeout behavior independently. A raw replay, changing `clientInfo.name`, merely seeing progress arrive on the wire or an SDK-level example cannot establish product benefit. Launch the client from a separate disposable project with an explicit fixture-only MCP configuration. The reference clone’s tracked `.mcp.json` starts `op`. Keep ambient servers, project auto-discovery and personal profile data out of the fixture. The reference repository is the indexing target only. Record client model/API permissions and spend separately from indexer egress.

| Observation for this client/repo/operation | Required action |
|---|---|
| Client supplies a token **or** full reindex exceeds its effective timeout | Run a bounded matched probe. When a token is available, compare the same real client/workload with emission suppressed vs a local measurement-only progress adapter using attributable work boundaries. Label this synthetic emission and exercise its cancellation/lifetime guard before use. Preserve the client-issued token and record displayed updates, cancellation deadline and task completion in each arm. A tokenless timeout still triggers investigation of native token support and the client outcome. Never insert a token on its behalf. |
| Client supplies a token **and** the probe establishes at least one benefit (visible progress or mitigation of the measured timeout) | Record **adopt** with the observed benefit. PROGRESS must deliver next. A visible, correlated advance is sufficient even if the timeout stays fixed. |
| Observations establish neither benefit for the measured pair | Record **decline for this pair**, with the no-token, no-visible-update or unchanged-deadline evidence as applicable. A short call with no token needs no progress A/B. Record display and reset as inapplicable for that invocation. No general conclusion about other clients follows. |
| Client/version, representative duration, deadline, token or required benefit observation is missing/inconclusive | Record **open** and name the missing observation. A timeout longer than the probe budget is not an observed timeout. No adoption, decline or passing MEASURE exit on a substitute workload. |

**Cost and stop.** Maximum one named client/version, repo, operation, and predeclared cost ceiling for this evidence decision. Default commercial spend **$0** on both client and indexer. A logged-in client or subscription does not authorize inference, account use, sending fixture data to a model, or a paid API call. Use an already-authorized invocation (including a genuinely local client) or keep the missing observation open until the owner supplies the exact authority and ceiling. One 120-minute allowance across MEASURE and the conditional delivered-client replay includes 15 minutes setup, 5 minutes cheap feasibility, up to four serial full runs at 20 minutes each, and 20 minutes reserved for drain/cleanup. Prefer baseline as the matched no-emission arm. Allow one completion control if the client times out, an emission arm and delivered replay on adopt. If a fresh suppressed arm is also necessary and cannot fit, seek a separately costed expansion or keep open. Stop admitting work at the limit; follow a live writer to safe exit, track any overrun, and never overlap or automatically retry it. Record authorized spend and actual usage by component. Artificially shortened deadlines can test mechanics only.

**Non-goals**

Durable jobs, progress on every fast query, a blanket interrupt inside transactions, and expanding vendor support are outside this measurement.

**Key files**

- `mcp_server/cli/tool_handlers.py` — `handle_reindex` has non-ready recovery/full-stage, ready full-stage, file and directory routes; `handle_write_summaries` combines a write fence with `process_scope`.
- `mcp_server/core/repo_resolver.py::run_repository_mutation`, `mcp_server/storage/git_index_manager.py`, `mcp_server/storage/repository_registry.py`, `mcp_server/indexing/lock_registry.py`.
- `mcp_server/indexing/summarization.py::ComprehensiveChunkWriter.process_scope`, `mcp_server/cli/task_reindex.py` (legacy progress reference); proposed `tests/test_mcp_sync_cancellation.py`.

**Depends on**

- WIRE

**Produces**

- IF-0-MEASURE-1

**Spec closeout policy**

- schema: spec_delta_closeout.v1 · decision: canonical_spec_update · target: observed cancellation/storage effects in compatibility evaluation · evidence: `july-storage.json`, `client-progress.json` · redaction_posture: metadata_only · malformed evidence: blocker_class=contract_bug.

### Phase 5 — Deliver progress when the measurement warrants it (PROGRESS)

**Objective**

Implement the adopted result of MEASURE for synchronous mutations. A measured decline closes this phase by recording the pair-specific disposition. An open gate leaves it pending.

**Exit criteria**

- [ ] EC-PROGRESS-1 — On adopt, plumb per-request token/context into synchronous `reindex` and `write_summaries`, including the measured full/staged route. Reuse actual writer progress at safe file/batch/stage boundaries. Send strictly increasing values for supplied active string/integer tokens, including integer zero. Use the SDK’s wire `progressToken` handling, preserve the exact string/integer type, exclude booleans, and keep token identity separate from request ID. Use a bounded/coalescing emitter with a documented rate cap, e.g. at most one update per second per request. Omit unknown totals. Cover reset counters across internal phases, repeated progress, backpressure, concurrent requests, no token, late callback, failed/finished/cancelled request and no further messages for its token. On decline, verify the MEASURE receipt and carry its exact scope. For an emitting run, observe ≥1 real frame before cancelling an active request. Coordinate receipt of cancel at the server, make the still-draining real reindex worker cross at least one more independently counted boundary and queue additional callbacks, then release the worker. Inspect all frames through exit and a successful unrelated call. Assert zero subsequent frames for the cancelled ID/token, preserve concurrent unrelated progress, and reject callbacks after normal/error settlement. Include a successful emitting token `0` with a distinct request ID and a delayed callback after a new request starts.
- [ ] EC-PROGRESS-2 — On adopt, the actual named client shows the previously identified benefit on the delivered implementation with the effective timeout and the named full-reindex fixture. Assert bounded notification count and correct final storage from a fresh reader. Pin normal synchronous returns, no durable handle and silence after cancellation. A measurement-only adapter cannot pass delivery acceptance. On decline, document the measured reason and reconsideration trigger, with no product change.

**Scope notes**

Lane A owns request lifetime and emission. Lane B owns safe writer callbacks and installed-client verification. Use the existing legacy callback shape only where those work paths coincide. Keep callbacks request-local so one cancellation cannot stop another caller. When adoption is triggered, inability to carry progress through the real slow path is an implementation gap. A scoped-directory demo cannot close it.

**Where suppression must hold.** At SDK 2.3.0 the dispatcher parses `_meta.progressToken` as a string/integer excluding bool and tests `is None`, so zero already works on its request-scoped path. On a matching inbound cancel it synchronously signals the dispatch context and cancels its scope. Its final result/error writer checks the flag. Request-scoped progress/notify checks context closure, which occurs on handler exit. Connection-wide notifications can bypass even that closure. The handler-facing `ServerRequestContext` does not publish the dispatch flag. The dispatcher *spawns* the notification observer; installing a middleware/notification handler alone proves no receive-before-send ordering. Baseline has no synchronous progress emitter and a shielded worker alone produces no progress frame. A post-cancel leak is a hazard to test on an emitting candidate. [SDK dispatcher](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/shared/jsonrpc_dispatcher.py#L625) · [SDK session](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/session.py#L426) · [Modern runner](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/server/runner.py#L758) · [July STDIO rule](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/2026-07-28/docs/specification/2026-07-28/basic/transports/stdio.mdx#cancellation)

Design both the measurement adapter and delivered emitter so incoming cancel, queued callbacks and final send share ordered request-lifetime ownership. A bounded per-call sender executing in the request cancel scope or an ordered receive/write guard can be tried. Use the supported request-scoped progress path where possible, serialize the cancel/complete decision against pending sends, invalidate queued work and clean up on success, failure and disconnect. A worker thread may publish observations to that queue. It may never independently write protocol frames. If ordering depends on a hook, prove it at the installed SDK boundary under backpressure, including callbacks scheduled before cancel that execute after it. A recorder-side adapter may instead close its output gate as it reads client cancel, before forwarding it, and discard queued notifications. A ticker may test UI plumbing only. Actual benefit and delivery require a real workload, credible advancement and the named client. Never synthesize a token. Do not infer a defect in AnyIO or pin a private SDK patch from this source analysis.

**Non-goals**

This feature does not turn requests into resumable handles or grant permission for remote egress.

**Key files**

- `mcp_server/cli/stdio_runner.py::_make_call_tool_handler`, `mcp_server/cli/tool_handlers.py`, `mcp_server/storage/git_index_manager.py`.
- `mcp_server/dispatcher/dispatcher_enhanced.py::EnhancedDispatcher.index_directory`, `mcp_server/indexing/summarization.py`; proposed `tests/test_mcp_sync_progress.py`.

**Depends on**

- MEASURE

**Produces**

- IF-0-PROGRESS-1

**Spec closeout policy**

- schema: spec_delta_closeout.v1 · decision: canonical_spec_update · target: measured pair and shipped/declined progress entry in compatibility evaluation · evidence: `client-progress.json` and, on adopt, `client-progress-delivered.json` · redaction_posture: metadata_only · malformed evidence: blocker_class=contract_bug.

### Phase 6 — Record compatibility limits and reopening conditions (CLAIMS)

**Objective**

Give operators a dated answer to “what can my client use?” and give the owner explicit reopening criteria for optional work. Finalize only claims with corresponding evidence.

**Exit criteria**

- [ ] EC-CLAIMS-1 — Publish a compatibility row for each tested revision/client with package, version, launch path, capability, fixture, verdict and evidence kind. Distinguish the fixture with Claude-shaped metadata, the actual installed client run, real PMCP, Python `ClientSession`, legacy raw Tasks, a local wheel and a delivered artifact. Report untested editor/runtime/platform combinations. Preserve v8’s original findings with an as-of note and a link to current claims. Update doc-contract tests to check both dates. Record corrected error-mode/cancel semantics and migration advice for callers that parse `isError`, expect code 0, or retry a timed-out mutation. Tell operators how to inspect readiness, generation and committed counts before retrying. Include tokenless timeout with a still-draining writer and fresh-process summary unavailability when observed.
- [ ] EC-CLAIMS-2 — Record the July Tasks decision as **deferred**. Reopen only when the product owner prioritizes deferred retrieval with a named workflow **and** an actual client declares the extension on an individual request, accepts a task handle and polls/consumes its final result **and** a supported SDK offers the integration or the owner accepts a bounded adapter estimate. Name the handle lifetime and recovery promise separately. All three conditions are necessary to start a new design. Capture an actual exchange against a compatible reference implementation if product evidence is needed before this server supports it.
- [ ] EC-CLAIMS-3 — Pin the synchronous fallback for an undeclared July caller, and the current synchronous response for a declaration unsupported by this server. Document the transport/auth, sampling, subscription and legacy-retirement decisions below. Preserve the project’s beta/controlled-rollout, language, semantic, dependency and deployment boundaries. Mark owner questions with the exact observation that would reopen them.
- [ ] EC-CLAIMS-4 — On the final integrated wheel reconcile source identities, per-phase receipts, partial/open rows and the actual docs. Replay installed dual-era behavior and all affected deterministic suites on the integrated candidate. A changed PMCP boundary or adopted client path needs its original evidence kind on the final behavior. Reuse an identical installed digest/configuration when available. A missing mandatory input leaves final acceptance open; an interim dated factual row and the D5 decision record can be published independently.

**Scope notes**

Lane A owns the compatibility matrix and migration text. Lane B reconciles source/evidence links and tests of the documented boundary.

| Choice | Disposition and reopening evidence |
|---|---|
| July Tasks lifecycle | Registry **Beta, to Core**, SEP-2663 **Final, Extensions Track**, dated extension schema **Stable**, TypeScript v0.2.3 **prerelease**, and Python SDK 2.3.0 **no extension implementation** describe different artifacts. The Claude Code matrix cell identifies a candidate client. It supplies no actual negotiation or result consumption. [Registry](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/fc5ae9668276a3acec47edcc16ef80f2e522c0f9/docs/extensions/overview.mdx) · [SEP](https://modelcontextprotocol.io/seps/2663-tasks-extension) · [Schema status](https://github.com/modelcontextprotocol/ext-tasks/blob/cc9aaac1047a9440b07486e38f37060bbebeef4c/README.md) · [TS release](https://github.com/modelcontextprotocol/ext-tasks/releases/tag/v0.2.3) · [SDK roadmap](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/ROADMAP.md) · [Client matrix](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/fc5ae9668276a3acec47edcc16ef80f2e522c0f9/docs/extensions/client-matrix.mdx) |
| Future extension wire contract | Discovery advertises `capabilities.extensions`; the client declares `io.modelcontextprotocol/tasks` in per-request client capabilities. A participating server may choose `resultType="task"`. The returned ID is immediately resolvable via `tasks/get`, which carries the eventual result/error. `tasks/update` supplies requested input. July `tasks/cancel` acknowledges intent with an otherwise empty complete result and permits eventual completion. Omit legacy `tasks/list` and blocking `tasks/result` on July. Undeclared clients retain the synchronous path. [Dated extension](https://github.com/modelcontextprotocol/ext-tasks/blob/cc9aaac1047a9440b07486e38f37060bbebeef4c/specification/2026-07-28/tasks.md) |
| Process lifetime vs restart | The existing dictionary supports retrieval within one process and retention window. Reopen process-lifetime retrieval on actual client polling, immediate resolvability and chosen expiry. Restart recovery additionally needs scoped persistent handles, safe retries, bounded retention, result correlation, crash/restart after creation or commit and recovery of an interrupted writer. Repository reindex checkpoints alone supply no task result. The owner chooses the stronger promise before funding it. Cost the adapter’s implementation, interoperability, maintenance per SDK minor and ongoing recovery tests. Initial feasibility is limited to a design estimate and one disposable reference-client exchange once authorized. Stop if any reopening condition or a bounded maintenance owner is missing. |
| HTTP/OAuth | A named remote/multi-principal consumer that local PMCP/STDIO cannot serve can reopen a distinct Streamable HTTP endpoint design. Require threat model, origin/bind and request/header checks, scoped per-request authentication, resource/audience binding, retry safety and isolation before a support claim. FastAPI stays admin/debug with its existing JWT boundary. The STDIO handshake stays process-local. |
| Other surfaces | Defer subscriptions/list changes until a named opt-in consumer needs a changing advertised surface. Freeze existing legacy sampling under capability **and** commercial-egress checks. Under July, even a claimed sampling capability cannot cause a server-initiated request. Use a configured permitted provider or report unavailability. Defer roots/logging expansion, resources/prompts, Skills, Apps, MRTR/elicitation and extra tracing without specific demand. Treat future core-roadmap proposals as watch items. |
| Legacy retirement and rollout | Reopen retirement only with usage/migration evidence for PMCP and other initialized clients and an owner-selected migration window. If a PMCP before/after check reveals broken client behavior, retain the redacted reproduction and gate rollout of the affected change on a verified consumer fix or explicit compatibility decision. Freeze current cache policy and search warmup unless the owner chooses a separate, measured product change. |

**Non-goals**

The November 10 record for v1.6.0 reports partial delivered acceptance, PMCP prepare/offline, unrun rehearsal/browser and deployed=false. This roadmap authorizes no deployment, renewed pilot, publication or support-tier promotion. Existing release gates continue to govern those actions. [V13 execution](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/docs/status/V13_EXECUTION.md) · [Release record](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/docs/operations/v13-release.md)

**Key files**

- `docs/SUPPORT_MATRIX.md`, `docs/status/MCP_COMPATIBILITY_EVALUATION.md`, `docs/status/MCP_BASELINE_COMPATIBILITY_AUDIT.md`, `docs/evaluations/mcpeval-prompt-pack.md`.
- `docs/validation/mcp-transport-decision.md`, `docs/validation/mcp-auth-boundary.md`, `docs/validation/ga-readiness-checklist.md`.
- `mcp_server/indexing/summarization.py::ChunkWriter._has_sampling_capability`, `mcp_server/cli/task_runtime.py::supports_tasks`; `tests/docs/test_mcpeval_surface_matrix.py`, `tests/docs/test_mcpeval_evidence_contract.py`.

**Depends on**

- TOOLS
- TASKS
- PROGRESS

**Produces**

- IF-0-CLAIMS-1

**Spec closeout policy**

- schema: spec_delta_closeout.v1 · decision: canonical_spec_update · targets: current support matrix and compatibility/decision docs listed above · evidence: `compatibility.json` and referenced phase receipts · redaction_posture: metadata_only · malformed evidence: blocker_class=contract_bug.

## Phase Dependency DAG

```text
WIRE ─┬─ TOOLS ──── TASKS ─────┐
      └─ MEASURE ── PROGRESS ──┴─ CLAIMS (integrated closeout)
```

WIRE supplies the reusable wheel fixture and shared outcome cases. TASKS fixture development can overlap TOOLS work after WIRE. TASKS closeout requires completed TOOLS, including its output matrix (IF-0-TOOLS-1) and verified baseline and after-tools PMCP observations (IF-0-TOOLS-2). MEASURE can proceed independently after WIRE. For sequential landings, ordered PMCP observations are baseline → unknown-tool candidate → cumulative task candidate. This orders the affected client-facing changes and their replay only. Keep concurrent edits to the shared dispatcher with a single integrator. Evidence preparation, dated corrections, D5 records and safe non-protocol changes can ship independently. PROGRESS needs a measured decision. Final CLAIMS reconciliation joins TOOLS, TASKS and PROGRESS; open MEASURE allows an interim compatibility report, never a final passing decision. #107 and chunker 8 have independent gates.

## Execution Notes

**Ownership.** Astra and Fable approved R2. R3 corrects the scheduling dependency raised by Neon and also identified by Fable. WIRE is the first available planning target after that review and owner direction. The implementation lead owns the evidence ledger and D4 observations. The product owner owns any change in search effects, packaged capability expansion, paid/external model authority, increased run cost, migration exceptions, optional new surfaces and release decisions. No new deployment, pilot, account provisioning, or qualification is part of this roadmap.

### PMCP checkpoints

Use one actual versioned gateway (3.0.3 is the inspected candidate) with disposable client config, one fixture backend, synthetic auth and no ambient servers. Retain the baseline wheel once from the frozen implementation, plus one verified wheel per changed candidate; match source/lock and wheel bytes at each checkpoint. The harness can be newer than the wheel: record its revision separately. Resolve installed gateway and backend identity, dependencies, expected wheel digest, operation/case and revision at *both* boundaries. Record forwarded/local status, observed code, tool flag, action/retry, and whether a usable result/status reached the caller. Missing operations are recorded explicitly with reason and raw server evidence; an unattempted or unreachable gateway path cannot be called a forwarded pass. Drive actual gateway catalog/describe/invoke/task wrappers. Do not log raw STDIO, gateway arguments or credentials.

| Checkpoint | Case inventory and proof owner |
|---|---|
| `before` (unchanged backend) | Record what actually happens on a valid call, unknown tool/method, invalid args, capacity refusal, forbidden mode, unauthenticated/wrong-secret task RPCs, active/terminal/raced cancel, unknown ID, invalid cursor, result/failed result and later authorized calls. Include configured-gate and unconfigured sessions. A baseline result of working, error 0 or a local short circuit is a measurement, never a candidate assertion. |
| `after-tools` (EC-TOOLS-3) | Repeat comparable inputs, auth state and gateway build. Assert the **new unknown-name boundary**, safe validation/errors, capacity’s existing text form and successful ordinary calls. Record the observed task behavior as an unchanged control. A TASKS-specific pre/post assertion belongs to its own checkpoint. This checkpoint has no TASKS acceptance obligation. |
| `after-tasks` (EC-TASKS-4/5/6) | Repeat task/raw gate denials, forbidden modes, active acceptance, both terminal-cancel orderings, pagination/ID faults, capacity, settled result and error retrieval. Compare the consumer outcome to baseline and the previous checkpoint. Assert forwarded backend changes and stable TOOLS behavior. Report a gateway’s own local denial and the independently verified server obligation. A real consumer break holds landing/rollout of that change until a verified fix or owner compatibility decision; no alternate proof silently closes it. |

Source suggests an unknown catalog tool and a forbidden augmentation may be rejected locally. PMCP 3.0.3 explicitly returns locally on a known terminal or untracked cancel. An active tracked cancel and result retrieval use the downstream request path. Races and auth/cursor exposure depend on actual state. Pair the gateway record with monitored child ingress/egress and prove a successful forwarded control on every run. Adopt zero-forward evidence only for a case actually attempted and locally handled. Mark an operation with no gateway API as unexposed and retain direct server proof. For source inspection, resolve the PMCP package directory from the gateway interpreter named in the run manifest and inspect `pmcp/tools/handlers.py` and `pmcp/client/manager.py` in that installation.

### Evidence handling

Use a fresh, private run directory per candidate/phase invocation whose absolute path is `MCP_PROTOCOL_EVIDENCE_ROOT`. Keep the wheel cache private and distinct. Each phase writer creates a new private subdirectory or filename without following symlinks, with mode 0700 for directories and 0600 for files. Reject traversal, overwritten or stale receipt paths. The parent collects only an allowlisted, versioned JSON projection and publishes it atomically before a temporary child install is torn down. Never dump raw messages to files or test failure reports. Use short-lived synthetic credentials and fixture-only data. Filter at collection, including PMCP stdout/stderr and any client stream. Do not inherit the pilot’s raw stdout/stderr logging. Capture direction, monotonic sequence/time, normalized request/token/task correlation (including token type, zero, presence), method, known code/flag, schema match, counters, authority/config class and verdict. Record only fixture-relative labels, normalized import-origin checks and digests of **sanitized** evidence. Exclude secrets, free-form error/data, command/env dumps, paths to personal profiles, URLs with credentials, source, search arguments/results, prompts, models’ replies and provider payloads. Exact scalar/error equality and sentinel absence are asserted in memory, with a typed success flag persisted.

Bind each receipt to schema, run nonce, exercise owner/EC IDs, evidence kind, timestamp, source revision and lock digest, wheel digest (or declared source-fixture runtime), harness identity, fixture/config hash, revision/client, observed child caps, elapsed time, counters, verdict and sanitized capture digest. Independent storage evidence uses a fresh reader or contender process with a separate observation ID. Pin expected identities from the run manifest independently of the receipt under test. Reference earlier checkpoints by digest plus manifest/run identity; their source revisions are intentionally different. Verify allowlist/schema, file containment, relational evidence, actual inputs and required observation cases. Negative controls must reject unexpected free text or seeded secrets in keys/values, unsafe destinations, stale/wrong-wheel evidence, forged links and missing/empty/skipped cases. Use runner `verification_evidence.append_evidence_entry(doc_path, entry)` for fresh original operational observations and a runner-stamped `verification.json` bound to the effective suite/log digest. Runner amendments keep original evidence kind. Proxy evidence requires a roadmap amendment and cannot waive the signed real-client or real-writer criteria.

**Provisioning and time.** WIRE adds a protocol-only invocation to the existing package helpers. Budget 20 minutes per distinct wheel build/locked install, 5 minutes for each short installed replay, and 30 minutes per PMCP checkpoint including gateway setup and safe shutdown; baseline, TOOLS, TASKS are three serial checkpoints (up to 90 minutes plus distinct wheel preparation). Plan at most baseline, TOOLS, TASKS and one integrated wheel, reuse identical digests and report actual cost. Reserve one integrated replay/check window up to 30 minutes plus, only for changed affected boundaries, a fresh scoped client replay under its original budget. Distinguish any additional wheel/replay needed by a separately delivered PROGRESS candidate in the manifest *before* starting; exceeding the cap leaves the affected item open for a newly costed schedule. Keep the D4 client allowance and any full release qualification separate. A budget expiry stops new work; drain and verify child exit before releasing shared admission.

**Execution limits.** Use an isolated worktree/environment during future implementation. Before each run inspect `free -h`, `/proc/loadavg`, `nproc`, available memory pressure and effective cgroup memory/CPU limits/current usage. Run narrow pytest files serially. Reserve package builds, full suites and a reference-repo index of comparable cost for shared-host admission and a single tracked run under the project lock. Use the documented cross-user admission mechanism or move heavy work to authorized CI. Respect the repo’s resource and interruption rules, including available memory near 6 GiB, loaded CPUs, swap pressure and no automatic relaunch after a kill. Identify owner/PID, private log and completion. If proof takes over about five minutes on one node, report proof cost and retain independent failure observations. Conformance harnesses targeting other transports do not qualify this STDIO implementation. Set explicit caps in the *effective backend and probe child*, including both clean-environment builders, the PMCP child-server config and reference reindex. Planning defaults: `MCP_MAX_PLUGIN_WORKERS=2`, `MCP_MAX_MEMORY_MB=512`, one build/index at a time; cap any compiler/native pools to two. The manager’s defaults are 16 and 1024. Its eviction/RSS budget is not a hard process-tree memory limit. Record effective manager settings and peak backend/worker RSS, use a bounded host job/cgroup (planning ceiling 2 CPUs and 4 GiB total including children, adjusted only with approved capacity), and report pressure/evictions/partial index quality. Confirm fixture remains representative under the cap. Prove a child seeing wrong settings fails preflight. Use headroom and narrow worker caps for focused tests, documented cross-user admission for heavy work, no per-user lock standing in for multi-user admission. A missing admission path defers heavy runs to authorized CI or later capacity. Keep existing 35% normal discovery floor. [Manager settings](https://github.com/Consiliency/Code-Index-MCP/blob/bcc0f60/mcp_server/plugins/memory_aware_manager.py#L580)

## Verification

For roadmap-only validation, run `phase-loop validate-roadmap specs/phase-plans-v14.md` from the repository root. Check the exit-criteria inventory, reference targets and Bash syntax separately.

The commands below are future, serial commands. This roadmap delivers the plan; the phase owners deliver the named test files, flags and validators. The current checkout lacks the receipt producers/validator and protocol-only switch. Running existing pytest files or today’s `release_smoke.py --wheel` cannot produce these verdicts. WIRE supplies the common shell driver at the proposed path `scripts/check_mcp_protocol_phase.sh`, the manifest/receipt CLI `scripts/protocol_receipts.py`, and the needed short installed probe. Later phases extend them in their own changes. Each plan sets its effective `automation.suite_command` to the corresponding literal command below. A local deterministic subset may pass independently of the full phase verdict.

| Phase | Effective suite command (from the verifier checkout) | Required operational receipts / selection |
|---|---|---|
| WIRE | `bash scripts/check_mcp_protocol_phase.sh WIRE` | `wire.json`, packaged modern retry and fresh legacy run, wheel/child identity, caps, catalog and origin. |
| TOOLS | `bash scripts/check_mcp_protocol_phase.sh TOOLS` | `tool-outcomes.json`, `pmcp-before.json`, `pmcp-after-tools.json`. Verify actual packaged reachability and injected paths have separate labels. |
| TASKS | `bash scripts/check_mcp_protocol_phase.sh TASKS` | `task-races.json`, `legacy-storage.json`, linked before/after-tools and `pmcp-after-tasks.json`. Require both real writer and protocol error correlation. |
| MEASURE | `bash scripts/check_mcp_protocol_phase.sh MEASURE` | `july-storage.json` and `client-progress.json`; distinct real writer and named client observations. |
| PROGRESS | `bash scripts/check_mcp_protocol_phase.sh PROGRESS` | Linked `client-progress.json`. On adopt require `client-progress-delivered.json` and an emitting wire-race proof. On decline validate the scoped reason and absence of a product change. Open exits nonzero. |
| CLAIMS | `bash scripts/check_mcp_protocol_phase.sh CLAIMS` | `compatibility.json`, integrated `wire.json`, exact upstream receipt references, links to supported/untested rows and conditional replays. |

**Inputs.** Use an isolated locked checkout with `uv sync --locked --extra dev` and the pinned interpreters. The implementation lead supplies an owner-private run manifest outside transient install directories. It binds separately the source under test, verifiers, baseline/candidate/installed bins, exact wheel and hash per checkpoint, fixture/authority and expected scenario IDs. Before claiming any observed behavior, the provisioning lane builds the wheel once from the corresponding clean source with the existing `release_smoke.build_wheel` helper into its retained private directory and validates installation from those bytes. The new short mode below composes its existing staged-wheel/digest and locked-environment checks, explicitly against the wheel’s source checkout. WIRE owns the identity check on installed children and `sys.executable` in development smoke. `MCP_PROTOCOL_EVIDENCE_ROOT` is a private *single run* path, `MCP_PROTOCOL_RUN_MANIFEST` points to the manifest, and the environment inputs used below must come from that manifest. No secrets in either. PMCP, wheel and named-client identity checks reject missing inputs. MEASURE owns the proposed `scripts/collect_mcp_client_progress.py` interface. With authority and admission established, use `uv run --locked --extra dev python scripts/collect_mcp_client_progress.py --stage measure --manifest "$MCP_PROTOCOL_RUN_MANIFEST" --root "$MCP_PROTOCOL_EVIDENCE_ROOT"` before the suite. On adopt PROGRESS uses the same command with `--stage delivered`. The collector resolves the approved client executable, version-specific argv, source/digest and namespaced fixture config from the private manifest, runs the cheap preflight before the expensive operation, observes the native client and drains the backend. The delivery arm disables the measurement adapter. Collecting once avoids repeating long-running or paid observations during validation. Where an external client needs operator evidence it is attached as a runner-stamped original observation and verified in-suite; a fixture or a manually authored pass flag cannot replace it.

**Driver contract.** The driver body below fixes the executable checks, phase selection and their failure behavior. New files are named explicitly. WIRE implements the common manifest validation, a pytest plugin to project collection/outcomes and sanitize diagnostics, and its own predicates. Each later phase adds exactly its phase selectors, negative tests and operational checks. `check_suite` rejects required case deselections, unexpected skips/xfails, an empty suite, and incomplete observations. For old paths that may skip on an unsupported platform bind the required case manifest to the admitted test platform and record other combinations as untested. Tests do not auto-skip when a required receipt cannot be collected. Sensitive failure text stays out of persisted stdout/stderr, JUnit and runner logs.

```bash
#!/usr/bin/env bash
set -euo pipefail
phase=${1:?supply a phase alias}
: "${MCP_PROTOCOL_EVIDENCE_ROOT:?private run directory}"
: "${MCP_PROTOCOL_RUN_MANIFEST:?private run manifest}"
export MCP_PROTOCOL_PHASE="$phase"
unset PYTEST_ADDOPTS PYTEST_XDIST_AUTO_NUM_WORKERS
runner=(uv run --locked --extra dev python)
receipt() {
  "${runner[@]}" scripts/protocol_receipts.py "$@" --phase "$phase" \
    --manifest "$MCP_PROTOCOL_RUN_MANIFEST" --root "$MCP_PROTOCOL_EVIDENCE_ROOT"
}
check_suite() {
  # The proposed plugin writes only a sanitized case manifest for this invocation.
  "${runner[@]}" -m pytest -o addopts= -o log_cli=false -q --no-cov --tb=no \
    --show-capture=no -p no:xdist -p tests.mcp_protocol_case_report "$@"
}
installed() {
  : "${MCP_PROTOCOL_WHEEL:?retained wheel}" "${MCP_PROTOCOL_WHEEL_SHA256:?expected digest}"
  "${runner[@]}" scripts/release_smoke.py --wheel --wheel-path "$MCP_PROTOCOL_WHEEL" \
    --wheel-sha256 "$MCP_PROTOCOL_WHEEL_SHA256" --protocol-only \
    --wire-receipt "$MCP_PROTOCOL_EVIDENCE_ROOT/wire.json"
}
pmcp() {
  # The test reads bin identities and install roots for THIS label from the manifest.
  MCP_PROTOCOL_CHECKPOINT="$1" check_suite tests/smoke/test_mcp_pmcp_consumer.py
}
wire_cases=(tests/test_mcp2_stdio_wire.py tests/smoke/test_mcpeval_sdk_surface.py
            tests/docs/test_mcpbase_baseline_audit.py)
tools_cases=(tests/test_mcp_tool_output_matrix.py tests/docs/test_mcpmeta_tool_metadata_contract.py
             tests/docs/test_mcpstruct_call_tool_contract.py tests/test_stdio_tool_descriptions.py)
task_cases=(tests/test_mcptasks_reindex.py tests/test_mcptasks_write_summaries.py
            tests/test_mcpauth_stdio_contract.py tests/test_issue_145_serve_during_rebuild.py)
doc_cases=(tests/docs/test_mcpeval_surface_matrix.py tests/docs/test_mcpeval_evidence_contract.py
           tests/docs/test_mcpeval_prompt_pack.py tests/docs/test_mcpauth_surface_alignment.py)

receipt preflight
case "$phase" in
  WIRE)
    check_suite "${wire_cases[@]}"
    installed
    ;;
  TOOLS)
    # Baseline checkpoint precedes the proposed error change; the test validates an
    # existing linked observation on identical bytes, or actually collects it.
    pmcp before
    check_suite "${tools_cases[@]}" tests/test_mcp2_stdio_wire.py
    pmcp after-tools
    ;;
  TASKS)
    check_suite tests/test_mcp2_stdio_wire.py tests/test_mcp_tool_output_matrix.py "${task_cases[@]}"
    receipt require-checkpoints before after-tools
    pmcp after-tasks
    ;;
  MEASURE)
    check_suite tests/test_mcp_sync_cancellation.py
    receipt require-observation client-progress.json
    ;;
  PROGRESS)
    decision=$(receipt decision)  # stdout is exactly adopt, decline or open
    case "$decision" in
      adopt)
        check_suite tests/test_mcp_sync_progress.py tests/test_mcp_sync_cancellation.py
        receipt require-observation client-progress-delivered.json
        ;;
      decline) receipt require-scoped-decline ;;
      *) exit 1 ;;
    esac
    ;;
  CLAIMS)
    check_suite "${doc_cases[@]}" "${wire_cases[@]}" "${tools_cases[@]}" "${task_cases[@]}" \
      tests/test_mcp_sync_cancellation.py
    installed
    decision=$(receipt decision)
    case "$decision" in
      adopt) check_suite tests/test_mcp_sync_progress.py ;;
      decline) receipt require-scoped-decline ;;
      *) exit 1 ;;
    esac
    receipt reconcile-integrated
    ;;
  *) exit 2 ;;
esac
check_suite tests/test_mcp_protocol_receipts.py
receipt verify
```

Each `check_suite` appends independently identifiable cases under the phase nonce. Operational tests write their own projected receipts; validator self-tests use a *different* temporary root and never satisfy the real run’s gate. The verifier reads expected values from checked-in phase contracts and the independently provisioned run manifest, checks observed cases against that manifest, and exits nonzero if a producer, expected checkpoint or proof is missing. It may not fabricate or update a receipt under validation. `reconcile-integrated` compares a regenerated docs inventory with the receipts, validates `compatibility.json` and maps all public claims to the observed artifact. If runtime bytes or relevant settings differ for an affected PMCP/client boundary, collect a new matching observation within budget or keep that claim open. Source-only and injected observations remain labeled. Integration tests must select the current candidate’s expected contract. Earlier checkpoint assertions apply only to their historical candidates.

| Negative fixture for the phase checker | Required nonzero result |
|---|---|
| WIRE | Receipt missing after temp cleanup, child on Python 3.13/SDK 1.27, mismatched digest, import from checkout, missing child cap, or unsupported-offer case supplied only by an in-memory peer. |
| TOOLS | Missing catalog member/branch, blanket schema, leaked sentinel, untagged injected writer, gateway-local result asserted as forwarded, missing actual baseline or missing after-tools. |
| TASKS | No post-settlement poll without a parked waiter, lost checkpoint, post-cancel outcome overwritten, capacity returned early, scalar reshaped, count without independent attribution, or absent task replay. |
| MEASURE | Cancel without active writer, conflicting storage/lock witness, missing client/duration/deadline, fabricated token, unmatched comparison, or adopt lacking client-issued token and observed benefit. Open may be persisted as evidence but cannot pass. |
| PROGRESS | Replayed adapter evidence presented as delivery, no pre-cancel emission, no worker advancement during drain, wrong/lost zero token, post-cancel send, missing delivered benefit, or decline without the original completed pair. |
| CLAIMS | Wrong integrated wheel, stale referenced digest, a dated row promoted beyond its evidence, fixture reported as packaged capability, or an open mandatory claim counted as passed. |

The phase owners produce `tool-outcomes.json` from tool and package fixtures, `task-races.json` and `legacy-storage.json` from worker and independent storage fixtures, `july-storage.json` from unconditional July checks, and `compatibility.json` from the CLAIMS inventory. A deterministic subset can run while an operational observation is open. The phase validator returns nonzero on any incomplete mandatory observation.

**Review handoff.** All implementation checkboxes are open. After a targeted panel recheck and owner direction, plan WIRE from the repository root with `codex-plan-phase specs/phase-plans-v14.md WIRE`.

```yaml
automation:
  status: complete
  artifact: specs/phase-plans-v14.md
  artifact_state: repository_edition
  verification_status: passed
  verification_scope: roadmap_structure_only
  implementation_verification: not_run
  next_phase: none
  next_skill: none
  next_command: none
  next_model_hint: none
  dispatch_condition: fresh_targeted_panel_recheck_then_owner_instruction
```
