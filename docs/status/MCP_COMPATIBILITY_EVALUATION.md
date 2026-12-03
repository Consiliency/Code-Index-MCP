# MCP Compatibility Evaluation

MCPEVAL recorded these v8 observations on 2026-05-04. The
[v14 WIRE qualification](../../specs/phase-plans-v14.md) covers the later
dual-era STDIO surface.

<!-- V14 CLAIMS START -->
## Interim compatibility evaluation, 2026-12-03

Final integration remains open. These dated rows apply only to the listed
configurations. Local STDIO and multi-repository operation remain beta, with
controlled rollout only. No editor, remote, fleet, alternate SDK, macOS or
Windows combination inherits a verdict from these rows.

| Case | Revision | Client | Runtime and launch | Fixture and capability | Verdict | Evidence tier | Receipt or record |
| --- | --- | --- | --- | --- | --- | --- | --- |
| wire-july | 2026-07-28 | Raw STDIO wire-probe/0 | index-it-mcp 1.6.0 local wheel, Linux x86-64, Python 3.14.10, MCP 2.3.0 | Empty client capabilities, discovery, search, offer retry and obsolete params.task | Observed synchronous complete results | installed wheel | WIRE #169 wire.json |
| wire-july-dev | 2026-07-28 | Claude-shaped claude-code/2.1.321 metadata | Development STDIO fixture | July metadata validation | Observed in fixture | development fixture | WIRE #169 pytest-development.json / test_mcp2_stdio_wire.py |
| wire-november | 2025-11-25 | Raw initialized STDIO | index-it-mcp 1.6.0 local wheel, Linux x86-64, Python 3.14.10, MCP 2.3.0 | Disposable repository, initialize and catalog | Observed | installed wheel | WIRE #169 wire.json |
| wire-model-2024-11-05 | 2024-11-05 | Raw initialized STDIO | MCP 2.3.0 November methods model | Development fixture, legacy inventory and projected envelopes | Observed in fixture | development fixture | WIRE legacy_2024-11-05 |
| wire-model-2025-03-26 | 2025-03-26 | Raw initialized STDIO | MCP 2.3.0 November methods model | Development fixture, legacy inventory and projected envelopes | Observed in fixture | development fixture | WIRE legacy_2025-03-26 |
| wire-model-2025-06-18 | 2025-06-18 | Raw initialized STDIO | MCP 2.3.0 November methods model | Development fixture, legacy inventory and projected envelopes | Observed in fixture | development fixture | WIRE legacy_2025-06-18 |
| wire-model-2025-11-25 | 2025-11-25 | Raw initialized STDIO | MCP 2.3.0 November methods model | Development fixture, legacy inventory and projected envelopes | Observed in fixture | development fixture | WIRE legacy_2025-11-25 |
| wire-fallback | July to initialized fallback | Synthetic peer | Development version selection | Unrecognized discovery, timeout and retry | Observed in fixture | synthetic peer | WIRE synthetic_peer |
| sdk-november | 2025-11-25 | Python ClientSession | MCP 2.3.0, development STDIO child | Official SDK contract smoke | Observed in fixture | development fixture | WIRE development_child_identity |
| tools-pmcp | 2025-11-25 | PMCP 3.0.3 | Packaged gateway and retained backend wheels | Ordinary before and after output, catalog and gateway comparison | Historical checkpoint attribution, with per-body verification status in the inventory | PMCP packaged checkpoint | TOOLS #172 / job 144046053349 |
| tasks-pmcp | 2025-11-25 | PMCP 3.0.3 | Packaged gateway and installed R4 backend wheel | Forwarded task polling, result, admission, capacity and cancellation race | Scoped TASKS exit | hosted packaged checkpoint | TASKS #176 reseal / #177 |
| tasks-pmcp-local | Gateway-local | PMCP 3.0.3 | Packaged gateway | Wrapper outcomes with no backend frame | Scoped gateway evidence | hosted packaged checkpoint | TASKS #176 reseal / #177 |
| tasks-direct-november | 2025-11-25 | Raw initialized STDIO | Installed R4 wheel | Direct guards and task RPC controls | Observed | packaged_stdio | TASKS #176 reseal / #177 |
| tasks-direct-july | 2026-07-28 | Raw discovered STDIO | Installed R4 wheel | Direct legacy task RPC controls | Observed | packaged_stdio | TASKS #176 reseal / #177 |
| tasks-storage-registry | Protocol-independent | Independent storage and registry observers | R4 instrumented development fixtures | Writer ownership and registry scheduling | Scoped supporting observations | independent_storage and injected_handler | TASKS #176 task-case-index.json / #177 |
| tasks-storage-november | 2025-11-25 | Writer and retrieval observers | R4 instrumented development fixtures | Writer fencing, parity and task admission | Scoped supporting observations | injected_handler | TASKS #176 task-case-index.json / #177 |
| tasks-wire | 2025-11-25 | Raw legacy Tasks | R4 development STDIO fixtures | Task retrieval, gates and result envelopes | Scoped TASKS exit | injected_handler | TASKS #176 task-case-index.json / #177 |
| tasks-directory-parity | 2025-11-25 | Raw legacy Tasks | Development STDIO fixture | Directory reindex via injected dispatcher.index_directory | Dispatch-error parity with ordinary request | injected_handler | TASKS #176 task-case-index.json cases[31], task-races-pytest.json |
| tasks-locked-summary-parity | 2025-11-25 | Raw legacy Tasks | Development STDIO fixture | SQLite-locked summary via injected ComprehensiveChunkWriter.can_summarize | Dispatch-error parity with ordinary request | injected_handler | TASKS #176 task-case-index.json cases[107], legacy-storage-pytest.json |
| tasks-packaged-comparator | 2025-11-25 | Raw legacy Tasks | Installed R4 wheel | Direct requests 21–24 | Failed-result comparator | packaged_stdio | TASKS #176 reseal / #177 |
| tasks-expiry | 2025-11-25 | Raw legacy Tasks | Installed R4 wheel with controlled clock | 1,000–5,000 ms fixture bounds, retrieval at 999 ms and expiry at 1,000 ms | Observed | local controlled-clock fixture | TASKS #176 task-expiry-wire.json / #177 |
| measure-storage | 2026-07-28 | Raw STDIO and independent SQLite observers | Retained wheel plus instrumented production writer fixtures | Scoped and staged reindex, configured summary writer, fresh-process summary unavailable | Historical scoped cancellation observations | installed reachability and instrumented storage | MEASURE #173 july-storage.json |
| measure-native | July negotiation unobserved | Claude Code, version unavailable | Offline collection, version probe skipped | Whole-repository reindex, native token, timeout, status and duration unobserved | Open | offline named-client record | MEASURE #173 client-progress.json |
| july-declaration | 2026-07-28 | Raw STDIO | Integrated candidate wheel pending | Undeclared, unsupported declaration and obsolete task parameter | Open packaged declaration replay | intended synchronous fallback for unsupported declaration | CLAIMS integrated wire.json pending |
| delivered | 2026-11-10 release record | PMCP prepare/offline | v1.6.0 delivered artifact | Partial delivered acceptance, rehearsal and browser unrun | deployed=false | delivered release record | V13 execution and v13-release.md |

### Operator guidance

Direct authenticated backend dispatch returns JSON-RPC `-32602` for unknown
tool names. PMCP handles unknown names locally. Direct November Tasks dispatch
returns `-32602` for unknown task IDs and invalid list cursors. PMCP forwards
unknown get/result and invalid-cursor requests with that backend RPC error.
The PMCP wrapper reports `ok: false` with no wrapper RPC code or usable result.

- **Unknown cancel** is local, with wrapper `ok: false`, no RPC code, no backend frame and no usable result.
- **Already-completed cancel** is a local acknowledgement with wrapper `ok: true`, task status `completed`, no RPC code, no backend frame and no usable result.
- **Forwarded completion-race cancel** returns backend RPC `-32602`, with wrapper `ok: false`, no wrapper RPC code and no usable result.

Unknown methods and
forbidden legacy task augmentation return `-32601`. Capacity and validation
failures can be text-only tool errors. Ordinary tool and domain results retain
their own envelope and status. Callers that parse `isError` or expect code 0
must inspect the RPC error envelope first and then interpret the ordinary
result.

November directory reindex and SQLite-locked summary dispatch errors matched
the ordinary route in the two injected-handler fixtures (sealed cases[31] and
cases[107]). The packaged failed-result comparator covers separate direct
requests 21–24.

For July requests, cancellation that wins the race suppresses the response
and may leave the writer draining. For November Tasks, accepted
`tasks/cancel` publishes a sticky `cancelled` state. If completion wins,
`tasks/cancel` returns `-32602` and the winning result remains retrievable
through `tasks/result`. A tokenless
timeout with a still-draining writer remains a native observation gap.
Controlled cancel fixtures establish the storage effects during drain.
Before retrying a timed-out mutation, wait for drain and use fresh reads to
inspect readiness, the selected generation and request-attributable
committed counts. For initialized Tasks, retrieve the settled result by its
task ID within the same process and retention window. Restart recovery
remains unqualified. The shipped 60,000 ms floor and clamp have registry
evidence.

Post-admission path-race and reindex zero-work retrieval remain open.
Fresh packaged processes observed summary unavailability. Configured
writers can reach summary capacity, whose packaged witness remains open.
Gateway-local dispositions and the `admission`, `registry` and `pmcp_local`
labels retain their evidence-only scopes. Both summary routes stop on a
zero-write pass. Persistently failing chunks may leave eligible chunks
unreached and repeat provider attempts. Roughly 33× is the modeled
pathological per-call attempt cost at the injected-provider tier.

### D5 decision, 2026-12-03

July Tasks is **deferred**. The installed WIRE probe observed synchronous
complete results with empty client capabilities. A separate installed
probe variant included obsolete `params.task` and still returned a
synchronous complete result. Synchronous fallback is the intended contract
for callers that declare the unsupported `io.modelcontextprotocol/tasks`
extension. The integrated packaged observation for that declaration is open.
Reopen only when all three conditions hold:

1. The product owner prioritizes a named deferred-retrieval workflow.
2. An actual client declares the extension per request, accepts a task handle,
   polls it and consumes its final result.
3. A supported SDK offers the integration or the owner accepts a bounded
   adapter estimate with maintenance ownership.

A separately authorized feasibility exchange may use one disposable reference
implementation. Cost implementation, interoperability, maintenance per SDK
minor and recovery tests. The [registry](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/fc5ae9668276a3acec47edcc16ef80f2e522c0f9/docs/extensions/overview.mdx)
labels Tasks Beta, to Core. [SEP-2663](https://modelcontextprotocol.io/seps/2663-tasks-extension)
is Final on the Extensions Track. The [dated extension schema](https://github.com/modelcontextprotocol/ext-tasks/blob/cc9aaac1047a9440b07486e38f37060bbebeef4c/README.md)
is Stable. The [TypeScript v0.2.3 release](https://github.com/modelcontextprotocol/ext-tasks/releases/tag/v0.2.3)
is a prerelease. The [Python SDK 2.3.0 roadmap](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/ROADMAP.md)
records no extension implementation. The [client matrix](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/fc5ae9668276a3acec47edcc16ef80f2e522c0f9/docs/extensions/client-matrix.mdx)
names Claude Code as a candidate without an observed exchange here.

A future participating server advertises `capabilities.extensions`. The
client declares `io.modelcontextprotocol/tasks` in per-request capabilities.
The server may return `resultType="task"` with an immediately resolvable
ID. `tasks/get` carries the eventual result or error, `tasks/update` supplies
requested input, and July `tasks/cancel` acknowledges intent with an empty
complete result while allowing eventual completion. July omits legacy
`tasks/list` and blocking `tasks/result`. Process-lifetime retrieval needs
polling, immediate resolution and chosen expiry. Restart recovery also needs
scoped persistent handles, safe retries, bounded retention, result
correlation, crash/restart after creation or commit and interrupted-writer
recovery. The owner chooses that promise before funding it.

Native MEASURE remains open with `client_version_probe_skipped`. The
MEASURE implementation lead owns the next authorized fixture-only July
status call with independent native status and deadline observers before
full reindex. #107 sampler recovery, chunker 8 qualification and C8 retain
independent gates. Sampler restart and prepared grammar cache evidence
cover their own paths. Offline first use, non-root operation and v7
migration retain their own qualification requirements.
<!-- V14 CLAIMS END -->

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

### WIRE intake for TOOLS

The accepted WIRE verifier revision was
`4588a6384f7563c779ae08697f235e71f48424bd`. The landed commit is
`0dfae0583a2b68ae60896bc88f183e698fb3b127`. The only tree difference
from the accepted verifier revision is the reviewed TOOLS phase plan.
The retained qualification binds the integrated `wire.json` SHA-256
`88f86014ee78a7df5439f7780a2a4482429d1fbce0f793b5cc84856b64540fa2`
and integrated runner `verification.json` SHA-256
`db5f70fa80448402cb445fcb0959c56f71878a7a387df38a8ee3aaf7cb42d3f1`.
The landed `verify_wire` and `verify_pytest` validators accepted the
original bodies against their retained `mcp_protocol_run.v1` manifest.
This records historical evidence validation. The fresh verifier uses
Python 3.14.10 with `mcp` and `mcp-types` 2.3.0.

The landed WIRE driver uses the absolute `MCP_PROTOCOL_VERIFIER_PYTHON`,
`scripts/protocol_receipts.py preflight --phase WIRE`,
`tests.mcp_protocol_case_report` and read-only receipt verification.
It binds the source and verifier revisions, lock, fixture, configuration,
wheel and install identity, scenario IDs, and the two-worker and 512 MiB
backend caps. The retained `mcp_protocol_wire.v1` receipt covers the
installed child identity, catalog order, November handshake and July
discovery envelopes. `scripts/release_smoke.py --protocol-provision`
accepts the source checkout, revision and install root. Replay uses
`--protocol-only --wheel --wheel-path`, `--wheel-sha256`,
`--install-root` and `--wire-receipt`.

## TASKS implementation

The TASKS base is landed TOOLS commit
`cedd0325c839784b10edde05399e11a408ddf787`. Its Git tree
`76f720080c234efd02aa7f725f741195a6bf90cd` is identical to the independently
qualified `9e19389420522720bf0a1a9c342637da6773e601`. The qualification was
run 47046076257, job 144046053349, artifact 15692060659. The full 373-row
matrix hashes to `c45e3a0d7ba2c9d6c763b195a983a643458c3f988e8360e4577d1be3a426e9ee`
and the complete outcomes receipt hashes to
`23126e5ebdf06535ec4369a80694f178a873b865b081306f7672234afc7416bf`.
The upstream wheel, four-revision SDK conversion, ordinary dispatch catch
behavior, TOOLS manifest and selectors, reporter, and PMCP 3.0.3 launcher
configuration are the TASKS baseline. The after-tasks verifier reads the
admitted before and after-tools checkpoints in place and checks the same
matrix for parity. It expects the five ordinary forbidden task-mode rows to
change from text tool errors to correlated JSON-RPC `-32601` errors.
[Exact TOOLS qualification job](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47046076257/job/144046053349)

The four handshake revisions use the pinned SDK's November 2025 methods
model. Earlier Tasks exposure is a project compatibility surface. With a
secret configured, the process handshake gates task get, result, list and
cancel before registry access. A pre-auth augmented handshake is rejected
before secret verification. July has no Tasks capability or extension and
retains synchronous behavior for calls carrying obsolete task metadata.

The registry publishes sticky cancellation and waits for the worker to exit
before exposing its settled result. An eligible record can be evicted after
both the creation-based advertised deadline and the local settlement-based
retrieval floor. Automatic expiry starts at settlement and pinned readers
retain the record through result copying. A retrieval response carries the
negotiated ordinary tool result or a correlated safe JSON-RPC error. A
failed unpublished reindex can record durable recovery state without
publishing a generation. Summary cancellation reports this request's own
commits, including commits that finish while the worker drains.

When a scoped reindex reaches a failure that the ordinary tool projects as
`isError: true`, task retrieval returns that same tool result with related-task
metadata and leaves the task failed. Unexpected task-runtime faults retain their
sanitized JSON-RPC error. Checkpoint progress records repository-relative paths
from the staged source tree. The TASKS gate requires independent case inventories,
correlates PMCP client and backend observations, and verifies the race and storage
receipts against the recorded inputs before sealing the run.

The December 3 board withheld the TASKS exit and interface freeze at `82e303b5`.
The EOF and SIGTERM evidence on that wheel is a local supplement covering orderly
exit within grace with an active writer. Forced exit remains outside that scope.

The exact-baseline supplemental capture remains retrospective. Run
46974028483 recorded a failed post-cancel admission without enough evidence
to diagnose its cause. The December 2 owner timing exception applies to
dispatch `9071a7cc` only. WIRE, TOOLS and offline MEASURE retain their
separate dispositions. Installed PMCP TASKS qualification requires its own
after-tasks receipt, including a same-session readmission and a separate
capacity run. The packaged stateless summary refusal and the injected
real-store summary writer have separate fixture coverage.

### December 3 TASKS repair and consumer evidence

Hosted run [47062989601](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47062989601)
recorded 268 required setup/call/teardown passes and 12 restored-input
rejection controls on `f7154515ec00d09cec484a7b4a41768e649ac506`. Of the
373 TOOLS parity rows, 368 matched and five November task-augmented
read-only calls returned the expected correlated `-32601`. The independent
recheck held that head for landing and TASKS exit after finding summary
failure divergence, inaccurate post-publication reindex attribution, and
four gaps in the final verifier.

The repair requires matched ordinary and task summary failure results with
classified refusal readiness, and a fresh registry and SQLite read after an
injected checkpoint cleanup failure following real publication. The
after-tasks gate records case IDs, distinct storage witnesses, and the
coupled client and backend TASKS observations. A declared test-side worker
fixture exercises PMCP 3.0.3 retrieval of a settled safe RPC error from the
installed backend. This fixture exercises the negotiated November path
without a live provider. The dated consumer verdict and exact revision,
wheel and receipt digests belong to the corresponding hosted evidence
ledger. The prior shutdown observations remain scoped to `82e303b5`.

### December 3 TASKS counter repair and freeze evidence

[Hosted run 47076043793](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47076043793)
recorded 272 passing cases and 17 restored-input controls on
`91b22c3edcb6658964da3a95f7da204acf71e3c2`. It verified all 373 TOOLS
comparison rows, with exactly the five expected November augmentation
changes. The board held this head when an independent SQLite-backed wire
pair measured one attempted missing summary on the ordinary path and two
on retrieval. Both routes selected the same one of two outstanding chunks,
and all independent reads found zero saved summaries. The repair aligns the
routed result with the ordinary attempt count and preserves the distinct
zero-work `persisted` flags and the direct worker contract.

A December 3 supplementary local diagnostic used the retained wheel from
run 47076043793, Python 3.14.10, MCP 2.3.0 and PMCP 3.0.3 with a disposable
gated repository and a test-side worker fault. Backend requests 13, 14 and
15 paired with gateway requests 25, 26 and 27. The task settled failed.
Retrieval produced sanitized `-32603` with no data or result. The full PMCP
wrapper reported failure and omitted the sentinel. The filtered response
digest was `4b47c3a9f2ff7a65aff66ad630042c35a6638dfa0ce53911099a2f19ac0de94b`.
The first local attempt required Python grammar provisioning. The neutral
path readmission diagnostic passed locally. The failure in hosted run
46974028483 remains undiagnosed. Shutdown coverage remains the historical
EOF and SIGTERM supplement on `82e303b5`, with current-wheel shutdown and
forced exit unverified.

The new TASKS index uses frozen WIRE outcome IDs, records fixture variants
and protocols independently, and links role-keyed storage and gateway
observations to their receipts. The same canonical outcome can have several
fixture variants. The [draft qualification record](https://github.com/Consiliency/Code-Index-MCP/pull/175#december-3-tasks-exact-head-evidence)
links the dated evidence ledger entry to its hosted job and artifact.
Run [47088165415](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47088165415)
stopped before tests because its shallow checkout lacked the required
landed TOOLS ancestor.

### December 3 TASKS write budget and attribution repair

Run [47088433039](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47088433039)
qualified the earlier `acec496c` receipt set at that revision. The board
subsequently held that head after reproducing a binding-limit and mixed-progress
difference between the ordinary summary route and task retrieval. The repaired
ordinary route uses the same per-pass selection, remaining success budget and
no-progress stop rule. Fresh paired SQLite fixtures exercise both route orders
with a binding limit, a nonbinding limit and a persistent failure between two
writable keys.

The repaired index records the pre-admission summary refusal at the admission
boundary, grounds race outcomes in correlated terminal observations and records
PMCP-local wrapper dispositions with separate links to direct server controls.
Direct checkpoint workers and registry clock observations have no negotiated
protocol. The [December 3 owner X2 disposition](evidence/tasks-r4-followup/README.md#owner-x2-disposition)
grants TASKS exit at the seven reviewed scopes and freezes the sealed IF-0-TASKS-1 case IDs.
The three index-local scope labels retain their evidence-only meaning. The [original R4 qualification entry](https://github.com/Consiliency/Code-Index-MCP/pull/175#december-3-tasks-budget-and-index-qualification)
retains its historical disposition. Historical qualification scopes and the
prior-wheel shutdown and unexpected-fault observations retain their attribution.

## TOOLS qualification, 2026-12-02

The hosted WIRE replay used the exact landed source and verifier
`0dfae0583a2b68ae60896bc88f183e698fb3b127`. The retained wheel SHA-256 was
`f1a19bb41f48c020a26d87bfdbb0d4b890aa1520c081a4ced1592582ca0a5fbb`.
The hosted PMCP run reinstalled those same wheel bytes in an isolated
environment with PMCP 3.0.3. The validated before receipt SHA-256 was
`f89cdd38f446f33938108596a688298e4ecc6f388635a370ec42176c12bb4106`.
The original run started at 20:19:52 UTC, before the dispatch commit
`9071a7c` at 20:23:13 UTC.
[Exact-baseline WIRE run](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46961007223)
[PMCP before run](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46962093594)

PMCP negotiated November 2025 with the installed STDIO backend. Ordinary
`list_plugins` calls reached the backend in both open and authenticated
sessions. PMCP resolved an unknown tool and an unrecognized task cancellation
locally. Unknown task get and result requests were forwarded and returned
`-32602`. A direct backend request for the unknown tool returned a tool
result with `isError: true`. The separate direct unknown-method request
returned `-32601`.

The first hosted candidate replay used backend and verifier `d453745`, wheel
SHA-256 `178b36b781dd7ef16951666d9482b3cd643335aaf5e1fc0ae56b6d382329c6d5`,
and after-tools receipt SHA-256
`423bcb4e71a96bb76ac4a3262a985cb2c5e71115352a8ca1f309ddc9888110e4`.
The paired direct requests observed the new unknown-name RPC fault and the
unchanged unknown-method code. PMCP continued to handle the unknown name
locally and forward ordinary calls. This replay covers the observed wrappers,
the direct lexical and status results in four protocol revisions, and the
recorded task boundary controls. The full active, terminal and raced task
lifecycle and configured provider mutation matrix are still open.
[First candidate replay](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46962835180)

The expanded hosted replay used the retained `55b5a7f` wheel and verifier
`8fa7ce9`. The wheel SHA-256 was
`03ede034891292b8ed327e8c41cfe1d5079ab262ff8e59f6bec9e09512b87bb3`.
The selected-suite receipt SHA-256 was
`866c606eff846ae7774d49ecf396ec2f8ebae5b5d1c2194286d0a8214556bcf9`,
and the after-tools receipt SHA-256 was
`f605d0c47747c89d076bc97df3d14b5a14ff15fd278bf9af2cb85b8d34ce956c`.
Fresh installed sessions checked the complete catalog and ordinary tool
envelopes across four protocol revisions. Fresh SQLite readers confirmed that
a staged rebuild published a different database containing the replacement
symbol. The obsolete summary and semantic mapping were absent from that
newly published generation. The observation covers replacement-generation
contents only. The standalone PMCP
task supplement in that run failed after the selected suite passed.
[Expanded candidate replay](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46966300491/attempts/2)

The selected replay reviewed before these verifier repairs used the same wheel, workflow commit
`2a267c4` and verifier `bae900d`. Its selected receipt SHA-256 was
`e07b42a409be5390cd5d256476e83e7647a7010b6e7dc7351ffef6cf80a78788`.
That verifier omitted invalid arguments from its comparison even though the
retained case records agreed. Its relay recorded matched backend replies,
which left empty reply lists insufficient to establish zero backend ingress.
The review reproduced false passes and withheld TOOLS phase exit.
[Selected replay before verifier repairs](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46969417808)

The hosted configured canary reused the `55b5a7f` wheel with a deterministic
loopback provider and authenticated Qdrant 1.17.0. It observed a successful
staged reindex, semantic readiness, and the expected top result for each of
two queries with different fixture vectors. The canary receipt SHA-256 was
`15dcd6686cf11563154f6c4a19707a5587e8a5b93e9b63e7a1cefeeb2939fe28`.
The same run exercised PMCP retrieval after successful, cancelled, and
failed tasks. PMCP forwarded cancellation of the active task and resolved
the terminal cancellation locally. The task receipt SHA-256 was
`d8b08741e0d3c2a8210ddee9211fc2adc34da810a8e3a71c6c824b464480b2cb`.
[Configured candidate and task replay](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46967547070)

The later task replay on the exact baseline wheel produced receipt SHA-256
`f06981a7d7aca2131890bbdb84b5946cb15cf22ebbf3b45c2bd4b0da0fa7b03e`.
The gateway wheel and dependency digests matched across runs, and the 27
paired case projections were identical. This supplement is a post-change
replay. The original before receipt remains the historical source for the
observations it contains. The original before job passed at 20:21:53 UTC on
December 2, 2026. Its downloaded receipt was verified at 20:22:10 UTC,
before the first dispatch edit at 20:22:37 UTC. The later comparison adds
the active and terminal cancel and successful, failed and cancelled retrieval
cases. The reviewed plan required those cases, capacity and raced cancellation
before the edit. The later baseline does not satisfy that chronology.
[Matched PMCP task baseline](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46967922211)

The later capacity and cancellation suite ran both retained wheels with
PMCP 3.0.3. The retrospective baseline on `0dfae05` produced
`ab5210f52b17f540b68c703d0a751398c77f0401f3bc02d275a9dafbf07c655e`.
The paired candidate on `55b5a7f` produced
`f22f72695a431b56937d05f0fb2c780d9c1816607bc287ead5db5595ef795bc2`.
Both runs admitted 256 reindex tasks in each gateway session. The next
request reached the backend and returned retry guidance with a tool error
and no task. The completion-first race recorded cancellation ingress,
worker completion and the backend's terminal-state refusal in that order.
The completed result remained retrievable. The packaged summary writer
reported unavailable before task admission, even with the registry full.
PMCP rejected invalid arguments locally on both wheels. Direct gated
invalid arguments before handshake changed from the required-query error
to handshake denial. After authorization, both wheels reported the
required query. These observations supplement the original chronology
and apply to the two wheel identities recorded in the run.
[Retrospective capacity and raced cancellation](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46974606330)

The TOOLS dispatch change returns JSON-RPC `-32602` for an authenticated
unknown tool, with the ordered public names in `error.data.available_tools`.
Callers that inspect `isError` for an unknown name should handle the RPC
exception and refresh their catalog with `tools/list`. Protected calls still
require the handshake when the server is configured with a client secret.

Source fixtures with real SQLite storage and injected provider responses
observed replacement of an obsolete summary and removal of its semantic
mapping through both explicit summary writing and sample persistence. A
successful sample batch with `persist=false` left both rows intact. After a
batch failure, per-chunk recovery could replace the summary and remove its
mapping with `persist=false`, even though the response's `persisted` field
remained false. The catalog marks both summary tools destructive and
describes that recovery behavior.

In the conditional search fixture, a lexical hit enqueued one chunk against
the served generation. The worker rejected the queued metadata before calling
the provider. A fresh SQLite reader found the original summary and mapping
intact. The fixture counts enqueue and storage separately because the
packaged stateless backend did not expose that writer path.

With the admitted inputs, `bash scripts/check_mcp_protocol_phase.sh TOOLS
--selected` runs the bounded suite and writes `tool-outcomes.json` with
its scope and receipt digests. The full TOOLS gate remains open for the
remaining outcome witnesses in the reviewed plan.

The reviewed selected replay did not establish the complete emission and
exclusion inventory, including plugin availability failure below the handler
and known task-shaped replies. It did not bind original metadata to
ready-empty, degraded, unavailable and served-stale outcomes. The configured
canary established semantic hits, while cold provider and lease operation
counts and Qdrant point replacement and deletion remained open. The selected
pytest receipt omitted the two exception-boundary controls, capacity and
counted successful dispatch. Source controls for ordinary authorization and
dispatch ran separately.

The integrated selected replay built and installed `baf8eba9` and used
that revision as its verifier. The wheel SHA-256 was
`49601f1268c3c2b10e4cc9ae3167c0811d6afd0ff3dc565db95c6b6a76e59b6e`.
The selected receipt SHA-256 was
`6ec5d0b20f3bd04074a3ecd2c29d236b5e589ee9f808766eafd6c7894c9cf93e`
and its correlated PMCP after-tools receipt SHA-256 was
`7ae48ba1dd1d61cc91d8836c8ce08801e26e530c783ba3a4cfdfbb21d1ddcd07`.
WIRE and selected TOOLS passed. The selected receipt links 34 mandatory
pytest outcomes, four installed protocol revisions and two configured
November and July effects sessions. Both configured sessions observed one
obsolete SQLite summary and one source point absent from the new active
generation. The old Qdrant collection retained its isolated point.
The workflow later failed at the separate task supplement comparison step.
[Integrated WIRE and selected TOOLS](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46977121550)

A separate successful workflow reinstalled that exact retained wheel and
repeated the capacity and cancellation comparison. The candidate supplement
SHA-256 was
`99fe258a79f8d8859cfe63fe9cef618dd6fe0b0cb4c939919ab202c5f294c842`,
and the comparison receipt SHA-256 was
`97d26d603f80908e86f10bd525d97149683454e5ad689279ee7d19a9187c5f5f`.
It matched the pinned retrospective baseline for the gateway cases,
including invalid arguments, capacity retry and raced cancellation. The
direct differences were the authenticated unknown-name RPC fault and
the handshake denial for gated invalid arguments before authorization.
The matched task evidence remains retrospective. The full phase still
requires the remaining planned outcome and effect coverage.
[Exact-wheel task supplement](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46978857026)

### 2026-12-02 sequencing decision for PR #172

At 22:14:25 UTC the migration owner accepted the dated retrospective evidence
for dispatch commit `9071a7cc`. This amends the SL-1.3 prerequisite to SL-2.3
for this landing only. The original baseline on the landed WIRE backend
`0dfae058` completed at 20:21:53 UTC and its receipt was verified at 20:22:10
UTC. The first dispatch edit was at 20:22:37 UTC and the commit followed at
20:23:13 UTC. The original receipt SHA-256 remains
`f89cdd38f446f33938108596a688298e4ecc6f388635a370ec42176c12bb4106`.
[Original pre-edit run](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46962093594)

The original capture omitted full capacity and retry, gated task
authentication controls, active and terminal cancellation, the completion-first
race and retrieval of actual completed, failed and cancelled results. The
owner accepted the separately timed, PMCP 3.0.3 retrospective baseline
(SHA-256 `ab5210f52b17f540b68c703d0a751398c77f0401f3bc02d275a9dafbf07c655e`)
and the exact-wheel comparison above as pre-landing evidence for those
cases. The baseline and comparison retain their original timestamps and
evidence kinds. The full TOOLS gate and independent presidential review
still apply.
[Retrospective baseline run](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46974606330)

| Retrospective observation | UTC timestamp | Collector and backend |
|---|---|---|
| Baseline replay | 21:31:22.628254 | Collector `34cc03cb`, backend `0dfae058`, wheel `f1a19bb41f48c020a26d87bfdbb0d4b890aa1520c081a4ced1592582ca0a5fbb` |
| Candidate replay | 21:54:58.301897 | Collector and backend `baf8eba9`, wheel `49601f1268c3c2b10e4cc9ae3167c0811d6afd0ff3dc565db95c6b6a76e59b6e`, comparison workflow `8026d4f6` |

Both retrospective legs used PMCP 3.0.3 wheel
`e02ddaf3ad34b97f19cb3c7faa6c337129aa4f03d74815911a9aa01d4d325925`
with dependency inventory
`79e122f5678256e9c2ae9e97c6a3f3be6381bdd61d4138a264b12c24e472dcf0`.
The gateway negotiated November. The separate direct sessions exercised
four protocol eras. The comparison proves the measured wrapper dispositions
and direct client differences on those named runtimes.

### Integration checks after the TOOLS sequencing decision

The candidate integrated main `2d95a9fb`, including the approved TASKS plan
and offline MEASURE. The driver retains WIRE, TOOLS selected qualification
and MEASURE storage collection entry points. The unqualified TOOLS
invocation checks the matching PMCP task supplement before reporting an
incomplete outcome inventory.

Local reference probes reused the earlier `baf8eba9` wheel. In November
and July the first ready status request made two successful Qdrant requests
and the warm repeat made no requests. Separate SDK calls with the real
semantic registry and an injected indexer counted generation-directory
creation, construction, and balanced leases on first use and reuse on the
warm call. The configured probes found the amended source point in the new
generation, retained the old collection, and observed publication to a
different collection on the same commit. Fresh reads after November
shutdown rechecked the active point and generation. These probes retain
their reference-wheel and fixture scope.

The hosted attempt for integration head `3d786652` stopped at the load
admission check before wheel construction. The earlier named-wheel
qualification and retrospective comparison remain the accepted evidence.
[Hosted admission result](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46986175486)

The subsequent hosted qualifier built `51deb3ed` and passed WIRE on wheel
SHA-256 `438b356838d491cb110a2251d56bb369a8897d32ab5e5e2cf91b78021f39f49e`.
Its TOOLS receipt records passing setup, call, and teardown for all 63
required cases among 224 collected nodes. The pytest invocation exited 1,
so the selected verifier and the new PMCP supplement did not run. The
retained wheel and individual passing witnesses remain available. The full
TOOLS gate stays open.
[Hosted exact-wheel run](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46987071275)

The hosted WIRE and selected TOOLS gates passed on source and verifier
`89c21290951ab2aef87f647b0e4d8f272907170e`. The retained wheel SHA-256 is
`2f152959818d481c1732f3aca5715f2378cbf3f4ea46db795577b18e5a326150`.
The WIRE receipt is
`0ec0c5f68c5dd94368cbe6efe1c4f342346169cc5f6adc81dd8bc6fc6170af08`
and the selected TOOLS receipt is
`953dd9103f3f59181f28c4af8aacfbc4f766909eae94d7fff78a25e236a59899`.
The selected suite collected 225 nodes and bound 63 required outcomes.
The later integrated supplement comparison step failed.
[Exact hosted selected qualification](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46989734078)

A separate hosted run reinstalled the exact `89c21290` wheel, independently
admitted its PMCP 3.0.3 launcher, and verified the capacity and lifecycle
comparison against the preserved retrospective baseline. The candidate
supplement is
`ce79c1fabf77ceabc0c34c2eb0a622c252b2dbea6ef9c4304b26f385f0f95adf`
and the comparison is
`48ceb0f68b83f97a16d6589b15f9dd21c7b1356fb594aac9aabc60b35553a86e`.
These receipts qualify the named wheel and scenarios. Full TOOLS exit
remains open for the complete outcome inventory and integrated admission.
[Exact hosted PMCP comparison](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46991298781)

### TOOLS outcome inventory and verifier boundary

The November and July inventories bind the ordered serialized catalog,
the catalog's output schemas, and independently expected outcomes. All
seven protected tools share authentication refusal, initialization failure,
handler exception, and empty response producers. The two latter cases
inject below dispatch and count handler entry. Each handler in the catalog
returns a nonempty response or a task admission, so an empty response
requires a fault at that boundary. Handshake returns before initialization
and before handler dispatch, which excludes those three producers for
handshake. All eight names can yield SDK input-validation and outer
dispatch errors as text-only results. The required-field validation case
applies to symbol lookup, search and handshake. The remaining input schemas
accept an empty argument object.

| Advertised tool | Production outcomes checked by the TOOLS verifier |
|---|---|
| `symbol_lookup` | Definition, ready miss, degraded miss, served-stale definition, unavailable index, resolution loss, out-of-root selector, unknown repository and empty symbol. |
| `search_code` | Legacy lexical list and modern wrapper, ready empty, local semantic hit, stale and degraded metadata, unavailable index and resolution loss, out-of-root scope, empty and whitespace queries, invalid limit and friction category, service exception and timeout, and both semantic refusals. The SDK enum stops an invalid source type before the handler's own validation. |
| `get_status` | Empty arguments, cold missing-index and ready objects, configured first-use semantic acquisition and warm reuse. Status reports readiness within its object. |
| `list_plugins` | Empty arguments, availability rows and state counts, and failure from within the availability producer. |
| `reindex` | Scoped file and merge, staged full publication, unchanged file with generation refresh, file failure, missing path, conflicting scopes, outside-root and outside-selected-repository refusals, unavailable context and full-rebuild-required refusal. November witnesses include task admission, whole-repository task refusal and file and directory task payloads with cancellation and null-error handling. |
| `write_summaries` | Conditional writer success and zero-work completion, absent backend and SQLite, out-of-root and unavailable/readiness refusals, and busy/rebuild writer fencing with zero and positive request-attributed commits. The task shape witnesses cover cancellation and zero work with `persisted: false`. |
| `summarize_sample` | Explicit paths, conflicting scopes and cross-repository paths, out-of-root and unavailable/readiness refusals, absent backend and SQLite, read-only and persisted batch results, fallback writes and writer fencing. Mixed results retain safe per-file I/O and batch errors alongside a successful sibling. |
| `handshake` | Right and wrong secrets, unconfigured gate and text-only invalid or missing arguments. The raw responses are checked for secret leakage. |

November also witnesses the runner's text-only forbidden-task refusal for
the five protected tools without task support. July checks that the legacy
task RPC is unexposed. Task payloads produced by controlled workers remain
distinct from packaged task admission. Unknown tool and method are
correlated RPC errors without a tool result schema.

The full TOOLS command verifies the freshly collected suite and its
projection together with the PMCP capacity and lifecycle comparison.
For run 46991298781 it pins the archived observation and its original
collector and launcher hashes. Admission independently checks the
installed PMCP package and dependency set. The archive still has to match
the admitted backend source, lock and wheel, as well as the retained
baseline, original timestamps and observed task controls. The dated
owner sequencing exception above applies to the retrospective checkpoint.

### 2026-12-02 full hosted TOOLS qualification

The capped hosted run passed WIRE and the full `check_mcp_protocol_phase.sh
TOOLS` command using the retained wheel from source
`89c21290951ab2aef87f647b0e4d8f272907170e` and verifier
`4d18ec0e684013ba4333f7ec6c8da46f89af2794`. The wheel SHA-256 is
`2f152959818d481c1732f3aca5715f2378cbf3f4ea46db795577b18e5a326150`.
The serial suite collected 228 nodes and bound 65 passing required cases
to 43 witness files. Both untouched fault controls passed, and the
blanket-schema and relabeled-writer mutations were rejected at their
production predicates. The job used a two-CPU, 4 GiB process-tree cap and
recorded a cgroup memory peak of 2,067,374,080 bytes.
[Full hosted qualification](https://github.com/Consiliency/Code-Index-MCP/actions/runs/46994818495)

| Receipt | SHA-256 |
|---|---|
| Full TOOLS outcomes | `b1b47210bfc6c6c54cc22d10d704f22011ff00bfb52e9323847789e3f0770dbc` |
| WIRE replay | `296b58c3760ac1abbbb9616ac3c1f54c8d36f714087168756a6f26664a958987` |
| TOOLS pytest binding | `e9af195a74a868b31ca1fdbcee87f463433ee4ffdb5e0be1821e84dd35c69eaa` |
| Integrated PMCP ordinary after-tools | `60c3531c06eb32d3ba46eb607a122c03d682724244e1f24ca16ab819c55806d5` |
| Original PMCP before | `f89cdd38f446f33938108596a688298e4ecc6f388635a370ec42176c12bb4106` |
| Archived PMCP task comparison | `48ceb0f68b83f97a16d6589b15f9dd21c7b1356fb594aac9aabc60b35553a86e` |

The full projection admits the authenticated ordinary after-tools
checkpoint collected in this run together with the PMCP 3.0.3 archived
task comparison for the same wheel. The retained retrospective baseline
was observed at 21:31:22.628254 UTC and the retained candidate supplement
at 23:09:13.251602 UTC. Their source identities and timestamps remain
as originally captured. The owner sequencing exception applies to the
enumerated dispatch controls. Independent review credited the named
observations and held full TOOLS exit on the submitted verifier, schema
and scoped failure reporting.

### TOOLS board repairs

A failed scoped reindex can persist a registry failure and leave a staged
database while the selected generation remains unchanged. When the staged
resolver records that outcome, the ordinary tool returns
`reindex_failed` with `cause: partial_index_failure`,
`mutation_performed: true` and `generation_published: false`. The index
stops serving queries once readiness changes to `missing_provenance`.
Reindex the registered repository synchronously without a file or nested
path scope to recover. Ordinary staged and directory responses use safe
details, while the index manager retains its diagnostics.

The repaired verifier compares each injected schema with the corresponding
catalog observed over STDIO and with the catalog producer in the admitted
wheel. It checks successful writer outcomes against the caller-visible
persistence flag and fresh SQLite reads. In the fallback sample case the
caller still observes `persisted: false` and the fixture observes an
overwrite. The worker-shape rows identify schema parity in November and
July. TASKS owns actual retrieval and settlement.

The Linux x86-64 hosted requalification ran WIRE and the unqualified
`bash scripts/check_mcp_protocol_phase.sh TOOLS` on wheel source
`e08610f0fc13372c7a738510b181b8e1a092d859` with verifier and PMCP
collector `9f7283fad7f4c3cdad8d9b74b7caad5b5ff9559a`. The WIRE-verified
wheel was retained and reinstalled by SHA-256
`264c0c23689419d679a971f27075ec2f471a342c5b92322c35e22d4585b7f44b`.
The runner recorded `TOOLS verify-full passed` under a two-CPU, 4 GiB
cap with a 2,153,820,160-byte peak. The suite collected 233 tests and
bound individual passes for 70 required cases, 52 witness files and
337 parity rows.
[Hosted qualification](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47003292527)

| Receipt | SHA-256 |
|---|---|
| Full TOOLS outcomes | `86f888880ac6a5051bc9fcf9c0ee1ece89264845e5d2163b0a3c173538725ada` |
| WIRE replay | `9f0a8a28babc25f7e4b9fbe2d250a4df74720a5687baff53692d725de4775d80` |
| TOOLS pytest binding | `5f2e710f6f59b63b5a5079cfd18bb4c48d3c1016fae48d3b8f69c00b2f63aaa5` |
| Ordinary PMCP after-tools | `8cf7825a53cf6265ed0e5ccfc2cf81dc570705f8254564612ebed6dd0452fbb5` |
| Exact-wheel PMCP supplement | `50e87538ebe6c2365d4ccab986a1b016a6438ed188caf25f9900ae8b219514e5` |
| PMCP supplement comparison | `e613c86c57cae899b9319e9174ed9f10c82e96e31d5b7813f75e799b9b9347d7` |
| Runner verification artifact | `09531080c4fe0f137c6dd14c0f66b7d8507c3156ec1b16a8c6292e87b1c225f2` |
| Sealed runner verification log | `db2b514313fa743cf24336d9f478741e53f1fa6c1c4c1afdc37ee1fe617e75b1` |

The PMCP 3.0.3 candidate supplement was observed at
2026-12-03 00:30:34.817352 UTC and compared against the retained
retrospective baseline. The original before and dated owner amendment
retain their recorded scope and timestamps. Qualification covers the
listed direct protocol eras, the November PMCP gateway, the configured
loopback provider and Qdrant fixtures, and the declared injected writers.
The packaged summary writer still refuses. Other client, platform and
provider combinations remain untested by this run. Independent review of
the repair is pending.

### TOOLS durable outcomes and parity

An admitted whole-repository rebuild failure, failed recovery, or failed
scoped update can leave the selected generation unchanged while persisting
a failed database and making the index unqueryable. The ordinary error
reports `mutation_performed: true`, `generation_published: false`,
`cause: partial_index_failure`, and the whole-repository recovery hint.
The manager retains its protected diagnostic. Fresh registry and disk
observations identify the failed database that a retry replaces. The
dirty-source and scoped-recovery refusals preserve the registry and disk
state observed immediately before each call.

The cancelled file and directory worker results retain their non-error
cancellation envelope and report the durable failure separately from
publication. Their parity rows are direct worker shapes. The November
and July catalogs reject a change to only `mutation_performed` on the
observed durable failure replies.

The verifier binds the installed explicit writer and both sample
refusals to the summarization-backend branch and rejects substitution
with the genuine handshake denial. The configured refusal fixtures
also bind the backend branch. Each modern era retains three distinct
zero-work summary outcomes. The serialized sync call reports
`persisted: true`. The direct normal and cancelled worker shapes report
`persisted: false`. All three carry a non-error flag. TASKS retains
actual task result retrieval and settlement.

Hosted qualification on Linux x86-64 passed WIRE, the exact-wheel PMCP
3.0.3 comparison, and the full
`bash scripts/check_mcp_protocol_phase.sh TOOLS` gate. The wheel source,
verifier, and PMCP collector were all
`19d0558f9079945b4a610cf7e33ff48924af4b29`. The compatibility note was
recorded after verification. The runner reported `TOOLS verify-full
passed` under a two-CPU, 4 GiB cap with a 2,173,960,192-byte peak. The
suite collected 233 tests and bound 70 required passes to 52 witnesses
and 353 parity rows.
[Hosted qualification](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47008161650/job/143921878668)

| Artifact | SHA-256 |
|---|---|
| Candidate wheel | `7667a661960266240702a95f7a48eb7e5d1d9e7382c67fac605d20545cb54772` |
| Full TOOLS outcomes | `0d9603c925515cfbd51048ccd01ff81385e87a617171582d6bb15b647aa25c7a` |
| TOOLS pytest binding | `e970272f087dd0a0fb7022a3e069013790726e922a1af025f113a5263ddb5092` |
| WIRE replay | `93300dffa61a8893177aa1da2bcec950916fe11c185bd8fd1d9690cedf8c10e7` |
| Ordinary PMCP after-tools | `85a9ebefde6a9d81d7c93c966b94674acae5f1670f441c8b46c2efd8fc48ed6c` |
| Exact-wheel PMCP supplement | `843a711c65d852000d2c9c19bdc3e27871ef4bfe6924aee168f8098c88eaecd3` |
| PMCP supplement comparison | `b8f55cd1de5f7fd75812147d8fc8de149ddc122b3981415b0ea98ca2d208461c` |
| Runner verification | `74da82e30c3a8c860900ff5221947cd3244b20556374aeeb3210c4d0b5bf08cc` |
| Sealed verification log | `7e38ed00c49a2fcaf9b526fd1bc6163a32400f8daf3b7a5a4f7219f40e7c24c8` |
| GitHub evidence archive | `915e068fb340dd2a838618eca609ee46c9bae7d4a9cb6089d252a44e4bbffc7a` |

The new candidate supplement was observed at 2026-12-03 01:14:12.284342
UTC. The original ordinary before capture, retrospective baseline, and
December 2 owner timing exception retain their original identities and
scope. The run used the configured loopback fixtures and declared injected
writers. It made no product model calls. WIRE was replayed and the merged
MEASURE evidence and TASKS plan were preserved. The new candidate awaits
the independent four-seat recheck.

### 2026-12-02 TOOLS ownership replacement and cancellation status

The November and July STDIO regressions exercised two schedules using a
real registry and SQLite index with injected timing. Before admission, the
losing reindex returned an ordinary `reindex_failed` error with
`mutation_performed: false`. Fresh reads found the same generation files
and history. After staging, replacement immediately before publication
returned `repository_owner_changed` with `mutation_performed: true`,
`generation_published: false`, `registry_failure_recorded: false`,
`failed_database_retained: true`, and `failed_history_recorded: true`.
Fresh reads opened the added database read-only and matched its generation
ID to the new failed history entry. Both schedules preserved the replacement
registration, including its selected generation, provenance and diagnostics.
The caller is directed to check current repository status after the late
failure. Both listed schemas admitted the observed results and rejected
contradictory retained-effect fields.

A separate local wire control used a malformed history file. Both modern
eras reported the retained database and `failed_history_recorded: false`.
The malformed history and replacement registration were preserved.

For the cancelled file and directory worker fixtures, November
`tasks/get` again returned “Reindex cancelled without publishing a
generation.” The same fixture registries returned the corrected worker
payload through November `tasks/result`, including the durable failure
cause, recovery hint, mutation and publication flags, and recovery wording
in the result. These wire controls start with a directly created worker
fixture. TASKS retains ownership of admission, cancellation settlement
and readmission.

Hosted WIRE, the exact-wheel PMCP 3.0.3 comparison, and the full TOOLS
gate passed on Linux x86-64. The wheel source, verifier, and PMCP collector
were all `24d8a531f6f563a3760fb650cfb559e77cca1758`. The suite collected 237 tests,
bound 74 required passes and 56 witnesses, and produced 357 parity rows.
The runner used a two-CPU, 4 GiB cap and recorded a
2,175,090,688-byte peak. The ownership replacement witnesses are
labeled injected timing fixtures and checked against the catalog listed by
the admitted wheel. The run made no product model calls.
[Hosted qualification](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47013802904) · [Sealed evidence archive](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47013802904/artifacts/15676044988)

| Artifact | SHA-256 |
|---|---|
| Candidate wheel | `01461e07fa3a238b746f6d16f3bf51edc9d79c5b97ffc86709e5390de5bbdfd5` |
| Full TOOLS outcomes | `5a48b70b5b20f56b5ade37c774d1d026fc221661e19781211f72f1ce86c4c138` |
| TOOLS pytest binding | `08a79dfc25ac3e6d246f3eefab61b5cf0b9291e8468e6f41f87a3a5893acb436` |
| WIRE replay | `33227ecf63186c360818a55af96e9417d7af7a47ee973fb61b1aba5683b1bb46` |
| Ordinary PMCP after-tools | `4f3cbc3fedea62a80be5a014b5e6edc1454d18e26443d07887517474e93c5a58` |
| Exact-wheel PMCP supplement | `c2452bd2472735f81ec256e4ce9d582e762faf68d60c544f515987c2add7db14` |
| PMCP supplement comparison | `f008bd5af7366f234754873aabdbb806f0ee5ae76f903f3dd9b0aa705d6407d9` |
| Runner verification | `751392d1c29fd07ab0527c6f7f376688d6a615baf80ffbf82153fd5b0f739391` |
| Sealed verification log | `8a158cb95a1769ee52b92c9103acef5ae2adc38c3299d1913fc73fd230b0b2e6` |
| GitHub evidence archive | `1e3e01890a643f311db502b6abfabaccc3ca2b77589b506c0fca3c99ddec65ef` |

The candidate PMCP supplement was observed at 2026-12-03 01:48:33.726688 UTC.
The original before capture, retrospective baseline and December 2 owner
timing decision keep their recorded identities and scope. This note was
added after verification. The repaired draft awaits independent review.

### 2026-12-03 TOOLS retained effects across cancellation and history faults

Each admitted rebuild allocates its own staged generation ID before opening
SQLite. Failed-stage cleanup attributes the retained database and history entry
to that ID. Registration failure remains guarded by the original registration
and selected generation. Ordinary whole-repository, file, and directory
reindex calls use the same retained-effect projection as the scoped task
worker. A recoverable history inspection error preserves the observed database
effect. In that case, `failed_history_recorded: false` means the history entry
could not be verified.

Real November task-augmented file and nested-directory calls accepted
cancellation while indexing after the registration was replaced. Both
`tasks/get` calls returned `cancelled` with “Reindex cancelled without publishing
a generation.” Both `tasks/result` calls returned a non-error result with
`mutation_performed: true`, `generation_published: false`,
`registry_failure_recorded: false`, and both retention flags true. The
`repository_owner_changed` result directs clients to check current repository
status before retrying. Fresh reads matched the full replacement registration
and found the staged database and its failed history entry. The November and
July catalogs accepted the result and rejected contradictory effects. The
July observation validates the November payload against the July catalog.
Current-owner cancellation retains the existing whole-repository recovery hint.

Both modern eras exercised ordinary whole-repository and file calls with an
injected history read error. Both reported a retained database and an
unverified history entry. A separate file case used malformed on-disk history
and reported the database alone. Readable history cases reported both durable
effects. Replacement before writer admission returned zero mutation and
preserved the generation files and history. The fixtures used real SQLite and
registration with controlled timing and no product model calls.

Hosted WIRE, the exact-wheel PMCP 3.0.3 comparisons, and the full TOOLS
gate passed on Linux x86-64 with a two-CPU, 4 GiB cap. The source, verifier,
and PMCP collector were all `f7e004291323b3d4ce94540f5990c1aa66132291`.
Full TOOLS completed in 338.997 seconds. The job recorded a peak cgroup
usage of 2,188,140,544 bytes. The suite collected 247 tests, bound 84 required
setup, call, and teardown passes, and verified 66 witness digests. The 369
distinct parity rows include all 357 prior rows. The remaining collected nodes
have no individual disposition in the export. A narrow source replay and a
replay importing the repaired modules from the unpacked hosted wheel each
passed 18 cases.
The original before checkpoint, immutable retrospective baseline, dated
timing decision, and offline MEASURE record retain their scope. This
qualification is limited to the recorded fixtures and named gateway.
[Hosted qualification](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47017906784/job/143951961243) ·
[Sealed evidence archive](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47017906784/artifacts/15678414035)

| Artifact | SHA-256 |
|---|---|
| Candidate wheel | `0434c9167ca92348c4af2b1b45385056068886b18e15a2032b6a568bed93f4dd` |
| Full TOOLS outcomes | `ed6cf23c3a89311ba751dc1ca3711e5221900ef1bbeb864f5aab1c63545083bc` |
| TOOLS pytest binding | `c9bbfa6719e17d1bb0844eb2bafffdc9fbd103bc06541941f0e8c32bbfbf109b` |
| WIRE replay | `f9026b35b296db5150f5181d84683e7acaa50c57d391cda0f887989ad859505a` |
| Ordinary PMCP after-tools | `1de84ddd195c465c7e2db184d990880127e2edc7d89c8975568e64fc1aafda38` |
| Exact-wheel PMCP supplement | `68314b37f64e0ddf3b9dd40229f823042f04cc22e1561565fcc6be0fe11be9ed` |
| PMCP supplement comparison | `f3d66b02412baaa0ce894a684fdd2e02d77a642188863e02ea4e1b86e64ebb3f` |
| Runner verification | `d3266178a8450f001c75f91514a8efc65f211e1c368b2546fc9a2bc4ee1b64b9` |
| Sealed verification log | `d9bb7bad6e373a9f208801d72d5ef2c7c5d4e68b4db02c6a25d6a2d6d53f2a2c` |
| GitHub evidence archive | `c12cf31368d5d6f0cfb3035e600349c32fb9146ce60a138f1ceddcd4a977d715` |

The PMCP candidate supplement was observed at `2026-12-03T02:18:45.900382+00:00`.

### 2026-12-03 TOOLS catalog and receipt verification

The November and July reindex catalogs require all six effect and recovery
fields for a cancelled mutation that retained an unpublished generation.
Both reject the result when all six fields are removed together. Those
catalogs rejected the retained-effect fields on a handshake refusal, but
still accepted positive writer counters on that branch. The catalogs
retain zero-work cancellation, cancellation after publication,
current-owner recovery guidance, and either verified retention effect on
its own. July validates the November task result against its own list.

The TOOLS verifier checks reply presence, the RPC fault, and the tool
outcome shape together before projecting parity. The hosted replay altered
13 genuine witnesses and recomputed their frame, witness, and suite
bindings. The full gate rejected all 13 and passed after the original bytes
were restored. The controls cover ordinary and cancelled owner replacement,
structured success and denial, RPC faults, task admission, and text errors.

Hosted WIRE, both PMCP 3.0.3 comparisons, and full TOOLS passed on Linux
x86-64. The source, verifier, and PMCP collector were
`5b21eb1831b87fe2ddeb6774fc21033c4fe6546f`. The qualification workflow was
`e68e2432b8820b0e531edf9c22e94ec1ec1e3800`. The serial TOOLS gate ran in
236.294 seconds with a two-CPU, 4 GiB cap and a peak cgroup usage of
2,199,674,880 bytes. The suite collected 253 tests, bound 90 required passes
and 66 witnesses, and reproduced all 369 prior parity rows. The other
collected nodes have no individual disposition in the export. The 20
focused source cases also passed with the runtime modules loaded from the
retained wheel. Separate file and directory controls produced zero-work
and post-publication cancellation results that both catalogs accepted.

The ordinary PMCP comparison preserved all 11 open and 15 gated case
objects. The supplemental comparison covered 271 open and 278 gated
capacity cases and 29 open and 36 gated lifecycle cases. Its candidate
capture was observed at `2026-12-03T02:58:51.450762+00:00`. The original
before receipt, retrospective baseline, dated dispatch timing amendment,
and offline MEASURE evidence retain their recorded scope. These fixtures
made no product model calls. Full TOOLS acceptance remains with the
independent panel.
[Hosted qualification](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47023423981/job/143970463484) ·
[Sealed evidence archive](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47023423981/artifacts/15680986135)

| Artifact | SHA-256 |
|---|---|
| Candidate wheel | `85dbdf081d8c2ac0d10206ca919e38cfd30f7d52d1c8581aa020a49ad8448527` |
| Full TOOLS outcomes | `4b6c408e005398e0a5f8c5e7a565d55ec7a03263808967d6ea21713f74b0428d` |
| TOOLS pytest binding | `effd84fe426bacdfaedb44174c3b97678eed1ab70fc6379188b58e9dab42f975` |
| Full-gate negative controls | `ee69a96815ed66979b0c2369fe363334eafb97382663c3def20919f057c5cace` |
| WIRE replay | `b8e795c8fd1cd7424bab1902844811fba6e9f8dfb72967966f6ab7a3e946cee5` |
| Ordinary PMCP after-tools | `7025c8fb1338acbc36ab903a7ef3cdda79cd56504c629fef231c2ee6312ea85f` |
| Exact-wheel PMCP supplement | `320bcb5d1c5d27b7c4f1e93556f6bcf4cec456579ef894cd2310d87b3f0d4d4a` |
| PMCP supplement comparison | `58118c20eb42d12a294e50902abdb16584b18275e3585afc4907b2c5d912e765` |
| Runner verification | `f3921a4b81cc5ddc94d2e4210af1fcbbe186feaeaf7233091d0709d74fbcafb0` |
| Sealed verification log | `5fa011aa144933d8cc2b6448a755cce5bf485a254378c423657f369b8886ab78` |
| GitHub evidence archive | `a21f3d06178268cd6588b1e202e25924938d664b3ac2d4975d2bf89bcf93f0c0` |

### 2026-12-03 TOOLS packaged envelope and refusal contracts

The installed unknown-name fault retains an absent result, JSON-RPC
`-32602`, and all eight public names in catalog order. Packaged case
records cannot choose the injected compatibility projection. The verifier
uses that projection only for the verified injected writer and reindex
blocker cases that historically omitted RPC columns.

The installed handshake denial records equality between decoded JSON text
and structured content from the same reply. The verifier requires this
observation for structured denials and checks the sealed denial frame.
RPC faults, text-only errors, and task admission retain their own envelope
contracts. The packaged probe also calls reindex before authentication
and records the actual two-field denial against the reindex catalog.

Reindex authentication, path, resolution transition, readiness, and scope
refusals have closed field sets. The handshake branch permits omitted
counts, zero counts, and an explicit `mutation_performed: false`.
The actual handshake denial omits those fields. Successful reindex and
admitted failure effects retain their own result variants.

The serialized Linux x86-64 run passed WIRE, both PMCP 3.0.3 comparisons,
and full TOOLS. The source, verifier, and PMCP collector were
`181eec1e0fe17d5135a33b92a509a5fd484d3711`. The qualification workflow was
`6f3b4e06b77dcfb59b009a8c6060368df139a107`. The full suite ran in 239.086
seconds under two CPUs and 4 GiB, with a 2,191,351,808-byte cgroup peak.
The export records 253 collected nodes, 90 individually bound passes,
and 66 witnesses. It preserves 369 existing parity rows and adds four
packaged reindex denials. All 432 shipped runtime files matched the source.

The production full gate rejected 29 mutations of genuine witnesses
after the frame, witness, and suite digests were recomputed. Both modern
eras cover the injected schema tag, reordered RPC names, false or absent
denial text parity, positive writer counts, and adjacent refusal shapes.
The gate passed with the original bytes restored and reproduced the exact
outcomes digest. The ordinary PMCP comparison kept 11 open and 15 gated
cases. The supplement kept 271 open and 278 gated capacity cases and 29
open and 36 gated lifecycle cases. Its candidate observation was
`2026-12-03T03:55:54.495433+00:00`. These fixtures made no product model
calls.
[Hosted qualification](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47030788316/job/143994841855) ·
[Sealed evidence archive](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47030788316/artifacts/15682869867)

| Artifact | SHA-256 |
|---|---|
| Candidate wheel | `11944ee3bc3fb462afe432bf13a2f9afa12b171450d0fbf18f9e65647a9a5d27` |
| Full TOOLS outcomes | `177cfeae2559ba522169525d45c53b65ae55974e9edf3bf19c6a080807419637` |
| TOOLS pytest binding | `9b68f2c343b20b22dec8eb63c8266e7504a640c1c8f01ce98c8763bc121f9067` |
| Full-gate controls | `9087972fc21b348f1a5992baf6de3b9cb1db5fbfd8ada7a40fb7b299483154d6` |
| WIRE replay | `34bfedb686d9389a87e0c99cacb178e4da11605ba66a8aaaf14e357cf61fa0d6` |
| Ordinary PMCP after-tools | `71862653384dde8b077e7b41ac5f3d208eb644e50c78201adb41e6a3bfe22b7a` |
| Exact-wheel PMCP supplement | `167ca1433eb4d74b3155d48b10969fcefe89811bd90c028a1b13497bb0517412` |
| PMCP supplement comparison | `d1f6abdf1cb6fbef9a4126df4314726632fd156fca04e75b149dd3b82cd3f667` |
| Runner verification | `bef6cc6dda4b1e1e37fd8a36c67c56b1a204d2c6a3b8e4bd00975814180b7291` |
| Sealed verification log | `8975bf9b75d99ad7dc0441155b167645f2518811c3db713a54254732242bbf76` |
| GitHub evidence archive | `fe529f0292820f47086099897f2f10e3e3827ae0e13587d3d6abbe2f05783cd8` |

EC-TOOLS-2, EC-TOOLS-3, EC-TOOLS-5, EC-TOOLS-4 runtime effects, WIRE,
and offline MEASURE retain their separately accepted scopes and origins.
The December 2 owner timing amendment remains scoped to the separable
dispatch change at `9071a7cc`. The original before capture and
retrospective baseline retain their observation dates. The full-gate
witness mutations are TOOLS SL-0 evidence. IF-0-TOOLS-2 adoption depends on
reconciling the accepted dispatcher and gateway evidence with the landed
bytes. IF-0-TOOLS-1, phase exit, and combined landing remain with
independent review.

## TOOLS parity witness repair after the ruling on `8aa8c8d8`

- Search timeout and mixed sample each require one checked frame per modern
  era. The verifier reduces that frame directly. An alternate map, when
  supplied, must contain exactly the same case ID and frame.
- The installed lexical fixture binds ready-session request 16 to file
  reindex and request 17 to staged full reindex. The verifier checks
  correlation, frame digest, mode, schema branch and the staged publication
  evidence before retaining the rows.
- Hosted requalification runs WIRE, the ordinary and retrospective PMCP
  comparisons, and full TOOLS against this repaired verifier. The hosted
  controls submit resealed substitutions and omitted and empty projections in
  both modern eras, then restore the witnesses and compare the parity rows.
  Run, revision and wheel attribution are recorded in the draft pull request.
  [Consiliency/Code-Index-MCP#172](https://github.com/Consiliency/Code-Index-MCP/pull/172)

## TOOLS mixed-sample persistence after the ruling on `65a449ac`

- The mixed-sample witness in each modern era records a paths-only request.
  Its branch-9 result must report `persisted: false` and contain exactly
  `files_processed`, `total_chunks`, `model_used`, `persisted`, and
  `files`. Witness capture checks the raw outcome against the request.
  The full verifier and parity projector check the recorded outcome
  against the paths-only fixture.
- The explicit `persist: true` sample control checks the same response
  contract against a genuine writer call. The SQLite witness verifies
  replacement of the existing summary and removal of its semantic mapping.
- Hosted qualification uses the exact candidate, including this note, for
  WIRE, both PMCP 3.0.3 comparisons and full TOOLS. It reseals each altered
  mixed-sample witness and checks rejection in both modern eras, restores the
  originals and compares all 373 parity rows against run 47035747771.
  The expected case index digest is
  `c45e3a0d7ba2c9d6c763b195a983a643458c3f988e8360e4577d1be3a426e9ee`.
  Run and artifact attribution are recorded in the draft pull request.
  [Consiliency/Code-Index-MCP#172](https://github.com/Consiliency/Code-Index-MCP/pull/172)
- Combined landing, full TOOLS exit and the IF-0-TOOLS-1 freeze remain
  pending independent review. IF-0-TOOLS-2 candidate acceptance applies to
  `65a449ac` under the previous ruling. Landed-byte adoption remains deferred.
  The original baseline chronology and December 2 owner timing amendment
  for dispatch `9071a7cc` retain their scope.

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
