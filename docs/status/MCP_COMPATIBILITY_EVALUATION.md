# MCP Compatibility Evaluation

MCPEVAL recorded these v8 observations on 2026-05-04. The
[v14 WIRE qualification](../../specs/phase-plans-v14.md) covers the later
dual-era STDIO surface.

## WIRE qualification, 2026-12-02

An installed `index-it-mcp` 1.6.0 wheel on Ubuntu x86-64 with Python 3.14.10
and the locked `mcp` and `mcp-types` 2.3.0 served the fixture through both
July discovery and a fresh November handshake. The packaged replay observed
source-matching symbol and lexical results, a ready miss, a linked-worktree
refusal, and an unsupported July offer followed by a successful retry in the
same process. Ordinary and obsolete-task-augmented scoped reindex calls both
completed synchronously and published a generation containing the expected
fixture symbol. The earlier GitHub Actions receipt used runtime and verifier
checkout `ed0e021a7fad988c3ced00ece5adbd618526b360`. Its frame inventory
predates the later verifier's PID and outcome identifiers.
[Earlier GitHub qualification run](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46932337402)

The subsequent Linux x86-64 replay reused the same wheel with verifier
`f9983f9d7a48b9372c12f3874c526d68021192ce`. Its integrated runner log
SHA-256 was `e0d154b0a66744f180644cf29b3a08d0b3e023262f969d0e739caf1aa63bfb20`.
Its packaged receipt SHA-256 was
`944f1201baba5d09d6df92b666ad77987937299f996b8dde89ed2dc6c89787b2`.
That replay observed 29 projected frames in seven server sessions. The 2 CPU
and 4 GiB combined limit applies to the earlier CI run.

Development wire tests exercise the four handshake-era offers under the
November 2025 methods model. The fixture feeds an injected `call_tool`
handler through the locked SDK's STDIO writer and checks the emitted JSON
lines, including key presence, explicit nulls and the JSON text fallback. The
version-selection controls used a synthetic peer. These observations cover
local STDIO on the tested platform and SDK pins. Named clients, remote
transports, alternate SDK pins, macOS wheels and Windows wheels were untested.

The December 2, 2026 writer and null observations came from verifier
`4837943b326f76cd493457bc94b506e5772d9b23` on Linux x86-64 with Python
3.14.10, a 2 CPU and 4 GiB process-tree ceiling, and backend settings of
two plugin workers and 512 MiB. The integrated wire receipt SHA-256 was
`a7bfd3f5f16f78e8155a6b11f3500311566ef11af6a02efc82205ad258900d85`.
The integrated runner log SHA-256 was
`c6401a0fea57e520c1d628a025a4169a4db54bcf7d1de8cefeb2808780a0c184`.
The storage observations establish the published generations and visible fixture
contents. For the middle catalog pair, the independent read follows frame 7
and precedes discovery and list at frames 8 and 9. Frames 6 and 7 supply auth
and query context. These reads cannot count SQLite transactions.

## Scope

- MCP spec target: `2025-11-25`
- Locked official Python SDK observed in this repo: `mcp==1.27.0`
- Primary MCP surface evaluated here: `mcp-index stdio` /
  `python -m mcp_server.cli.stdio_runner`
- Secondary HTTP surface: FastAPI admin/debug only; not an MCP transport.
  FastAPI is the admin/debug HTTP surface for this repository.

## Observed client evidence

The v8 observations from `tests/smoke/test_mcpeval_sdk_surface.py` covered
these official Python SDK behaviors:

- initialize the STDIO server and observe MCP task capabilities
- list tools with deterministic metadata including `title`, `outputSchema`, and
  `execution.taskSupport`
- call ready-path tools and receive object-shaped `structuredContent` plus JSON
  text fallback
- observe fail-closed readiness behavior with `index_unavailable` and
  `safe_fallback: "native_search"` for an unsupported linked worktree
- create a task-backed `reindex`, poll `tasks/get`, inspect `tasks/list`, and
  retrieve the terminal `tasks/result` payload

## Compatibility matrix

| Surface | v8 posture | Evidence | Notes |
|---|---|---|---|
| Official Python MCP SDK over STDIO | Verified | `tests/smoke/test_mcpbase_stdio_smoke.py`, `tests/smoke/test_mcpeval_sdk_surface.py` | Phase-owned end-to-end evidence for initialize, tools/list, tools/call, and tasks |
| Claude Code over STDIO | Documented, contract-aligned | `README.md`, `docs/GETTING_STARTED.md`, `docs/MCP_CONFIGURATION.md` | Inference from the same STDIO server contract and checked config examples; no separate vendor-harness smoke in MCPEVAL |
| Cursor or another editor that launches STDIO MCP servers | Documented, not separately phase-smoked | `docs/GETTING_STARTED.md`, `docs/MCP_CONFIGURATION.md` | Expected only if the client honors the standard STDIO MCP tools/tasks contract |
| FastAPI admin/debug HTTP gateway | Supported as admin/debug HTTP only | `docs/validation/mcp-transport-decision.md` | Not an MCP transport and not a Streamable HTTP endpoint |
| Streamable HTTP MCP | Deferred | `docs/validation/mcp-transport-decision.md` | Requires a distinct remote MCP phase, endpoint, tests, and auth story before support claims expand |

## Prompt-pack coverage

`docs/evaluations/mcpeval-prompt-pack.md` freezes a read-only prompt corpus with
stable answer constraints for:

- `get_status` posture
- ready-path `search_code`
- ready-path `symbol_lookup`
- readiness failure handling with `index_unavailable`
- multi-repo scoping with the `repository` argument
- unsupported sibling worktrees
- semantic-query refusal posture
- task-oriented `reindex` guidance
- transport and auth boundary reminders

## Unsupported or deferred surfaces

- Remote MCP transport is intentionally deferred in v8.
- The FastAPI gateway is intentionally documented as admin/debug HTTP, not MCP.
- `MCP_CLIENT_SECRET` is a local STDIO handshake guard only; it is not remote
  MCP authorization.
- Same-repo sibling worktrees and non-ready repository states remain fail-closed
  for query trust. Clients must honor `index_unavailable` instead of treating
  the repo as queried successfully.
- Semantic query support remains readiness-gated and may refuse with
  semantic-specific metadata when summaries or vectors are not ready.

## Verification commands

```bash
uv run pytest \
  tests/smoke/test_mcpbase_stdio_smoke.py \
  tests/smoke/test_mcpeval_sdk_surface.py \
  tests/docs/test_mcpeval_prompt_pack.py \
  tests/docs/test_mcpeval_surface_matrix.py \
  tests/docs/test_mcpeval_evidence_contract.py \
  -q --no-cov
```

<!-- V14 MEASURE START -->
## V14 MEASURE cancellation and client evidence

- July storage receipt SHA-256 `93810cc994de3c01de00d45f66abc086c344d432c5bf40c7ad41bcae98390f12`
- Named-client receipt SHA-256 `007b9be1ec766f1a2cf19aaf6289ca563d2ffa5d5f2bf4c5999996faa50038d5`

| Operation | Cancel barrier | Observed storage effect |
| --- | --- | --- |
| scoped | first transaction | 0 committed stage markers and 0 selected markers in the previous generation at cancel. Drain selected the published generation with 3 markers |
| scoped | committed stage | 1 committed stage markers and 0 selected markers in the previous generation at cancel. Drain selected the published generation with 3 markers |
| staged | first transaction | 0 committed stage markers and 0 selected markers in the previous generation at cancel. Drain selected the published generation with 3 markers |
| staged | before publish | 3 committed stage markers and 0 selected markers in the previous generation at cancel. Drain selected the published generation with 3 markers |
| staged | after publish | 3 committed stage markers and 3 selected markers in the new generation at cancel. Drain selected the published generation with 3 markers |
| summary | provider pending | 1 preexisting fixture row, 3 rows committed by the earlier request batch, 0 of 4 target rows at the barrier, 0 after drain |
| summary | provider returned | 1 preexisting fixture row, 3 rows committed by the earlier request batch, 0 of 4 target rows at the barrier, 0 after drain |

The retained entrypoint negotiated July, handled an ordinary status call and returned a provider-unavailable result for summaries. The cancellation rows come from instrumented production writer paths in disposable stores with matched uncancelled runs. The scoped fixture used a ready registration with older selected file rows. The summary fixture supplied a deterministic provider. One process probed the held writer lock and a separate process acquired it after release. Counts describe the three changed markers. Fresh reads confirmed the baseline markers while the previous generation was selected.

The cancelled requests produced zero related notifications or responses through transport EOF. Each unrelated request received exactly one response, including the successful calls after writer settlement. Synchronous token suppression remains unexercised because these writers emitted no progress notifications.

Client pair: Claude Code (version unavailable) and the whole-repository reindex of Consiliency/Code-Index-MCP. Disposition: **open**.
The offline collection skipped the client version probe. Native invocation authority is absent. Native July negotiation, token, timeout, status and full-operation duration remain unobserved. Observed client and indexer spend was $0.
Owner: MEASURE implementation lead. Next condition: complete a fixture-only July status call with independent native status and deadline observations before full reindex.
<!-- V14 MEASURE END -->
