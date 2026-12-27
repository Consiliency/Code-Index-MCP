# V13 Manual Execution

Last updated November 10, 2026. The work was done on branch
`codex/v13-audit-remediation` and merged to main as `3453137`
(Code-Index-MCP#97). Release acceptance is recorded in
`docs/operations/v13-release.md`.

The publication entries and the Progress table give the state on that date. The
checkpoint sections record their own day. Where they say that PREP is not
accepted or that Code-Index-MCP#97 is a draft, the October 12 acceptance has
replaced that.

## November 10 v1.6.0 Publication

v1.6.0 was published once from `959e052` (tree `eb8110b`) by Release
Automation run 42726533325: PyPI wheel and sdist (`Requires-Dist: mcp<2.4,>=2.2`),
GitHub release, and signed image
`ghcr.io/consiliency/code-index-mcp@sha256:db5547ea…`. It is recorded as
published=true; acceptance is partial; deployed=false. See "1.6.0 Delivered
Acceptance" in `docs/operations/v13-release.md`. Registry digests, cosign
verification, delivered release smoke (locked, unconstrained and container),
co-installs with PMCP 3.0.3 and phase-loop-runtime 0.7.30, and PMCP prepare and
offline (13/13 goals) passed on dev0. PMCP rehearsal and browser were not run.
Only `1.5.1` and `1.6.0` remain unyanked on PyPI. dev0 runs build `c24d3cd`
(1.5.1 code plus #129), not 1.6.0. No issue closure is claimed.

## November 9 v1.5.1 Corrective Publication

v1.5.1 was published once from `13470d0` (tree `ff36908`) by Release
Automation run 42550570039: PyPI wheel and sdist (`Requires-Dist: mcp<2,>=1.27`),
GitHub release, and signed image
`ghcr.io/consiliency/code-index-mcp@sha256:68da7158…`. It is recorded as
published=true; delivered acceptance passed for the wheel and image, with PMCP
offline, rehearsal and browser not run; deployed=false. See "1.5.1 Delivered
Acceptance" in `docs/operations/v13-release.md`. A plain
`pip install index-it-mcp==1.5.1` resolves `mcp` 1.30.0 and STDIO starts, so the
1.5.0 defect is fixed. The PMCP pilot fixture still gets no prefetched grammar
cache. dev0 still runs build `b79cc7c`. No issue closure is claimed.

## November 8 v1.5.0 Publication

v1.5.0 was published once from `81980d0` (tree `5d43fdf`) by Release
Automation run 42539192667: PyPI wheel and sdist, GitHub release, and signed
image `ghcr.io/consiliency/code-index-mcp@sha256:6ef6aa54…`. It is recorded as
published=true, accepted=false (partial), deployed=false. See "1.5.0 Delivered
Acceptance" in `docs/operations/v13-release.md`. Registry digests, cosign
verification, delivered release smoke, the lock-constrained wheel, the image and
PMCP prepare passed on dev0. An unconstrained PyPI install resolves `mcp` 2.x and
cannot start STDIO. PMCP offline failed on the pilot fixture's cold grammar
cache, and rehearsal and browser were not run. dev0 still runs build `b79cc7c`.
No issue closure is claimed.

## October 12 PREP Acceptance

Exact candidate `799d9e8` (tree `dcfbbef`) passed the one October 12 pilot:
10/10 functional goals; search p95 39.9 ms lexical and 113.2 ms semantic, and
symbol p95 48.7 ms, under the unchanged limits. Its allowance is consumed. One
index-attestation signing dispatch succeeded and passed the production
verifier. All four seats reconciled AGREE with no blockers. By owner decision,
the Gemini seat reconciled on Gemini 3.8 Flash (High) because Gemini 3.1 Pro
(High) is no longer offered. Code-Index-MCP#97 merged to main as `3453137`
with the same tree.

v1.4.1 was published once from that commit (Release Automation run
38337612139): PyPI wheel and sdist, GitHub release, and signed image
`ghcr.io/consiliency/code-index-mcp@sha256:5e6efbdc…`. Registry-delivered
acceptance passed on `ai`: delivered `release_smoke.py` (wheel, STDIO, HTTP,
schema, non-root lifecycle, cosign verification) and PMCP prepare, offline,
rehearsal and browser modes. No live inference was repeated. Deployment and
cohort readiness are not claimed.

## October 12 Per-Role Concurrency Checkpoint

Candidate `d3f1f0e` ran the one October 4 replacement pilot. It passed 10/10
functional goals with no surviving processes, then failed the semantic search
p95 limit at 775.345 ms against 500 ms. Its allowance is consumed. The partial
receipt and both copies of its ledger stay read-only; no `live.json` exists.
The slow samples were query embeddings waiting behind enrichment summaries in
the guard's single global request slot. The owner amended the guard to admit
one in-flight request per provider role. Budget, deadline, workload and
thresholds are unchanged. The owner conditionally approved one more pilot at
`.phase-loop/runs/v13-PILOT-allowance-20261012/`; it may run only after every
exact-source gate and four new approvals pass. Signing is unused, and
Code-Index-MCP#97 remains draft. PREP is not accepted.

## October 4 Replacement Pilot Checkpoint

Exact candidate `dddbdc0` passed 4,062 tests, the local Agent Gate, protected
Agent Gate and Docker checks, both Qdrant modes, installed PMCP checks, browser
interactions and synthetic rehearsal. Sol 6, Sol 5.6, Opus 5.5 and Gemini 3.1
Pro each approved the complete candidate. The September 15 live allowance then
admitted one 33-unit embedding provenance request and blocked with
`unsettled_transport`; no live receipt was produced. The `ai` providers are
healthy locally, while direct access from dev0 is refused. Signing was not
dispatched, and Code-Index-MCP#97 remains draft.

The owner authorized one separately named replacement on October 4 under the
same 100000-unit, 900-second, concurrency-one limits. This candidate change
keeps the failed ledger readable but unwritable and binds live admission to a
new ledger. The changed candidate requires new exact-source gates and four-seat
review before admission. PREP is not accepted.

## Progress

| Phase | Status | Evidence |
| --- | --- | --- |
| FREEZE | Accepted; owner decisions approved | `docs/validation/v13/FREEZE.json` |
| DIST | Accepted | `docs/validation/v13/DIST.json`; IF-0-DIST-1 |
| STATE | Accepted | `docs/validation/v13/STATE.json`; IF-0-STATE-1 |
| SAFETY | Accepted | `docs/validation/v13/SAFETY.json`; IF-0-SAFETY-1 |
| DATA | Accepted | `docs/validation/v13/DATA.json`; IF-0-DATA-1 |
| PILOT | Historical source accepted; repairs require revalidation | `docs/validation/v13/PILOT.json`; original IF-0-PILOT-1 unchanged |
| PREP | Accepted | Exact `799d9e8`: October 12 live pilot, one signing dispatch and four-seat reconciliation passed; merged as `3453137` |
| SHIP | v1.4.1 published and accepted; v1.5.0 published, acceptance partial; v1.5.1 published, wheel and image accepted; v1.6.0 published, acceptance partial | v1.4.1 run 38337612139: delivered acceptance passed. v1.5.0 run 42539192667: published, not accepted (unbounded `mcp` pin; PMCP offline grammar-cache gap). v1.5.1 run 42550570039: wheel (locked and unconstrained) and image acceptance passed; PMCP prepare passed; offline, rehearsal and browser not run. v1.6.0 run 42726533325: wheel, image, co-installs and PMCP prepare/offline passed; rehearsal and browser not run. None is deployed; no issue closure claimed |

The four-seat reconciled roadmap remains unchanged at SHA-256
`178b8328d8e7dc76ddc0804d7b72d3ccddb55e23577a3d52cb7cbd70d5fd5308`.
Its planning acceptance and the Grok requested-route/self-description caveat
remain in `specs/phase-plans-v13_reviews.md`.

## FREEZE Work

- Preserved the seven original roadmap/review/audit inputs byte-for-byte in this isolated worktree.
- Added `plans/phase-plan-v13-FREEZE.md`, with three serial lanes and explicit ownership.
- Added `docs/contracts/v13-freeze.json`: 33 finding mappings, all 19 application-table policies, shared ownership/admission and operational evidence contracts.
- Added offline structural and acceptance checks plus 13 passing contract tests.
- Installed locked dependencies in this worktree's own Python 3.12 environment.
- After the owner's explicit approval, reran acceptance successfully and emitted IF-0-FREEZE-1.
- Original main checkout, its index, unrelated worktrees and original v9 phase-loop history were not modified.

The independent verification helper (not the outer phase-loop runner) produced
`.phase-loop/runs/v13-FREEZE-20260911/verification.json` and its sealed log.
Summary: **13 passed in 1.98s; structural exit 0; acceptance exit 0**.
The earlier owner-decision blocker is resolved, not bypassed.

## Approved Owner Decisions

1. Synthetic-only local inference pilot: 100,000 total embedding input tokens including retries; 15 minutes maximum; no commercial egress or real fleet indexes.
2. Manual signing-only GitHub OIDC attestation job: five-minute cap; no new routine hosted CI and no private source/index uploads. Keep enforce-mode verification. Proposed mechanism follows the [GitHub attestation contract](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations); do not claim the signing workflow performed a local build.

The owner's reply "Approved" on 2026-09-11 explicitly accepted both proposals.
Approval is recorded in the contract and receipt; the original acceptance
command and standalone verification helper passed. Further publication/recovery
decisions remain in their phase's explicit gates.

The upstream startup warning remains tracked by [agent-harness#819](https://github.com/Consiliency/agent-harness/issues/819).
Normal closeout recovered and blocked synthetic invalid inputs in both tested
import orders earlier; this is not a reason to bypass candidate-specific checks.

## DIST Checkpoint

- SQL migrations are packaged, loaded as installed resources, reconciled transactionally, and checked for fresh/partial-upgrade/reopen parity.
- Preopened pooled connections refresh schema visibility; in-memory stores retain their database across connection boundaries.
- Real isolated wheel STDIO and configured non-root container HTTP workflows cover registration, indexing, queries, no match, refusal and restart.
- Corrected staged reindex output schemas and HTTP symbol line bounds exposed by those installed workflows.
- BAML generator/runtime/client are pinned and reproducible; historical tests, workflow census, changed-path routing and support/coverage documentation are aligned.
- The first stamped run recorded 2,975 broad-suite passes and 313 phase-suite passes, but rejected acceptance because the separately invoked Git integration command selected zero tests. Its evidence remains intact under `.phase-loop/runs/v13-DIST-20260911-final/`.
- Explicit integration selection exposed a pooled-schema regression; the focused reproducer and all nine Git integration tests now pass (16 combined tests). A new full stamped run must accept the final candidate, including wheel/image hashes, before IF-0-DIST-1 is produced.
- Subsequent installed checks exposed a source-only skip cache suppressing unchanged files in an empty staged database. Destination-content validation and a two-store regression now pass; the installed wheel passes again. This is a narrow distribution prerequisite, not acceptance of STATE's full generation/cache contract.

## Resume

DIST final candidate `3e99c40` passed all seven recorded commands, the locked
environment refresh and the 314-test phase suite. Broad offline baseline:
2,977 passed, 153 skipped, 31 deselected. Separately selected Git integration:
9 passed. Installed wheel and configured non-root image passed real workflows
and restart. Artifact hashes and exclusions are in the DIST receipt. Earlier
failed attempts remain preserved and are not accepted evidence.

The DIST plan's unchecked gate/exit checklists are the historical pre-acceptance
snapshot bound by its receipt. They are not the current closeout status. Preserve
those hashed plan bytes; `docs/validation/v13/DIST.json` is the acceptance record.

PREP is accepted and v1.4.1 is published and delivered-accepted (see
"October 12 PREP Acceptance"). Do not rerun PREP or the live pilot: their
allowances are consumed and not repeatable. Remaining SHIP work is controlled
rollout (deployed and cohort-ready) and issue closure, each by owner decision.
Do not restart v9 or infer v13 completion from old primary-checkout state.

## PREP Candidate

### Fifth Diagnostic Repair Checkpoint

The exact next freeze is recorded outside tracked source in
`.phase-loop/runs/v13-PREP-fifth-repairs-20260917/panel/materials.json`, alongside
the runner's source/tree hashes and immutable file inventory. It does not exist
until freeze succeeds. Tracked progress prose cannot contain its own final Git
commit without changing that commit; neither this checkpoint nor an older
receipt substitutes for the exact-candidate runtime record.

Frozen candidate `df5a969` is not accepted. Its broad offline run recorded 3587
passes, 150 skips, 31 deselections and two stale release-topology assertions;
the phase suite recorded 362 passes and separate Git checks 140 passes. Installed
offline, synthetic-provider rehearsal and actual admin/PMCP Inspector browser
checks passed. Browser proof included ready/no-match queries, sibling refusal,
reindex, reconnect and shutdown with no owned child survivors. These receipts
are source-bound and do not transfer automatically to the repair candidate.

All original-candidate batches have finished with audited requested models and
no out-of-snapshot reads; these are still batch reports, not whole-seat approval.
Fifth repairs remain isolated until the next clean freeze. Findings cover copied-sidecar verification, bounded artifact selection
and pointer commands, retry-safe file mutations, rerun guards, damaged-index
sync, graph generation fencing and registration-scoped retirement. Targeted
checks also cover artifact restore owner races, automatic-sync admission,
wheel source/dependency binding, ambiguous container launch cleanup and atomic
signing intent records. A broad intermediate run passed 3685 tests and exposed
eight stale fixture/document expectations, now corrected. The cancellation,
pilot, signing, metadata and rescan group subsequently passed 273 tests; wheel
and signing checks passed 100, and digest-only workflow/installer checks 95.
Container releases now use the signed digest asset, not mutable version/latest
GHCR promotion. Both installer configurations pin that reference; delivered
image checks bind labels and certificate workflow SHA to the accepted source.
All four full-candidate approvals remain outstanding. Fresh complete-candidate
verification and four independent
seat verdicts are still required. No renewed inference, signing, merge or
publication has occurred. The authoritative roadmap and historical accepted
receipts remain unchanged.

### Fourth Diagnostic Repair Checkpoint

Candidate `4f4e55e` was rejected. The panel found additional publication,
shutdown, semantic partial-failure, stale-registration, ignore-policy and
release-evidence defects. Fourth repairs are under verification in the isolated
`codex/v13-panel-fourth-repairs` worktree. They include immutable draft assets,
full-only normal restores, bounded retirement, owner-scoped watcher cleanup,
private evidence snapshots, pre-signing integrity checks, delivered-artifact
smoke modes and accepted-source/create-only release guards.

All old-candidate batches finished; this is not full independent seat approval.
Fable's first batch failed due to disk exhaustion and must be reread. Other
batch reports and audited reads remain diagnostic evidence. The old candidate's
3527 broad and 140 Git passes do not supersede failed container/phase/browser
checks. Fresh exact-source tests, installed/UI evidence and all four independent
code verdicts remain required before either one-shot effect, followed by final
cross-model reconciliation. No renewed pilot, signing, merge or publication
has occurred at this checkpoint; historical accepted phase receipts are unchanged.

### Earlier Candidate Preparation

The patch version is 1.4.1. Seven release-metadata assertions reproduced the old
version and inconsistent active docs before repair; the initial focused run
now passes 30 tests. Locked refresh changes only the root distribution version.
An offline lock re-resolution lacked cached BAML metadata for another Python
version; the existing complete lock was retained and its root version updated,
then `uv sync --locked --python 3.12 --extra dev` passed without dependency drift.
Later verification counts and candidate identities belong in external receipts.

The accepted live PILOT used 24,267 input units, 82 requests and 44.579 seconds.
Its allowance expired at approximately 08:24 UTC September 12. The PREP validator
consumes its original-source records read-only only after exact runtime and
dependency comparisons; it does not claim a new live run of 1.4.1.
Fresh version-specific operational checks and final four-seat review remain
required. GitHub had no v1.4.1 tag and PyPI returned 404 during preparation.
Publication recovery and rollout restrictions are in `docs/operations/v13-release.md`.

Final panel/check metadata is retained outside the frozen candidate tree. The
tracked `docs/validation/v13/PREP.json` is explicitly pending; accepted external
evidence must be located and hash-bound by the SHIP handoff and qualified PR
comment before any merge. No PREP acceptance or publication is claimed here.

### PREP Review Repairs

Candidate `6310af8` failed ten active release assertions and diagnostic code
review. The assertions and reproduced runtime defects were repaired under an
explicit ownership amendment to `plans/phase-plan-v13-PREP.md`. Repairs cover
signed metadata/identity and fresh extraction, ignored-file bookkeeping,
staged cancellation, shutdown errors, tool schemas, generation profile reads,
timestamps, client retirement and complete cross-repository language scope.
Actual mixed-language indexing additionally exposed a persisted JS alias mismatch.

The first repair gate passed 131 focused controls and 140 Git-manager tests;
the broad suite reported 3371 passed, one failed, 150 skipped, 31 deselected.
The failure exposed callers comparing canonical requested paths with the
temporary staged root. It was reproduced for task file/directory operations
and corrected without removing the containment guard. That rejected gate is
retained; the complete original local command set must pass again.
Both Qdrant modes and the non-root container passed separate diagnostic checks,
including six lifecycle cases without surviving children. These checks do not
substitute for frozen-candidate acceptance after the final bookkeeping repair.

First-round diagnostic review batches 01-03 are not final approval; Gemini
batch01 reviewed only roadmap prose. Batches 04-10 of the rejected candidate
were paused. All four exact seats must review the repaired final candidate and
reconcile peer findings. No provider refusal or substitute was accepted.

The runtime changed, so the strict version-only comparator must refuse the old
PILOT evidence. A fresh synthetic pilot (100000 input units, 900 seconds,
concurrency one) and one five-minute metadata-signing validation job were
requested separately at that checkpoint and subsequently approved September 15. Never reset the expired
original ledger or redispatch its consumed job. No real inference or new
signing ran during these repairs. Code-Index-MCP#97 remains a draft; there were
no open Code-Index-MCP issues at the September 12 live check. SHIP is not started.

### PREP Verified Checkpoint

Repaired source `f789fa183e36cd869aeda8c70462b6853cb997b3` is pushed to draft
Code-Index-MCP#97. The fresh local gate passed all ten command nodes, locked
refresh and 179 phase tests: 134 focused controls, 140 separate Git-manager
tests, and 3374 broad offline passes with 150 skips and 31 deselections.
The installed wheel and non-root container passed actual query/restart/privacy
and six lifecycle cases. Both Qdrant modes passed 19 controls each. Installed
PMCP provisioning/offline goals and the fake-provider rehearsal passed.

All eight browser goals passed in a fresh browser2 fixture on the same source:
admin queries, no-match, one reindex, sibling refusal, Inspector queries,
disconnect/reconnect and post-reindex search. Only the expected admin HTTP503
appeared in the console; Inspector had no errors or warnings. Result-only
screenshots were inspected. All owned browser children stopped within 1.217
seconds, with no survivors. The first diagnostic screenshot is excluded because
Swagger's generated request displayed its temporary authorization header;
no screenshot containing credentials is included in the accepted browser receipt.

Evidence paths and SHA-256 values are in `docs/validation/v13/PREP.json`.
Those are local verification receipts, not PREP acceptance or panel approval.
The original live ledger was checked read-only and remains byte-identical at
24267 input units and 82 requests. No new real inference or signing was run.
The strict version-only comparator correctly rejects runtime drift; its refusal
is a negative control, not a passed release gate. Final candidate review and
four-seat cross-model reconciliation remain unrun on the repaired source.
That historical execution attempt closed blocked on additional allowances;
the roadmap and historical phase receipts are unchanged.

### Current PREP Repair Checkpoint

The owner approved both bounded replacement allowances on September 15 and
the confined, pointer-based manual four-seat route on September 17. Neither
replacement allowance has been consumed. The approved identities, mandatory
ordering and read boundaries are in `plans/phase-plan-v13-PREP.md`.

Candidate `5219192` passed the full local runner, including 3449 broad offline
tests, 140 separate Git-manager tests, both Qdrant modes and container smoke.
Its diagnostic panel was not accepted: Sol disagreed with concrete blockers,
Grok partially agreed, Fable agreed with explicit coverage limitations, and
Gemini remained coverage-incomplete. Reports and the expected-red reproductions
are preserved under `.phase-loop/runs/v13-PREP-5219192-20260917/`.

The next candidate repairs prepared Release upload/discovery, bounded Actions
ZIP extraction, signed-digest container promotion, one-shot signing reduction,
watcher retirement, whole-generation task refusal, post-publication trace
failures and HTTP error privacy. Installed CLI coverage exposed the additional
SQLite-schema-7 artifact mismatch; validation now follows the SQLite runtime
version and rejects unknown future schemas. The focused repair suite passed
261 tests before this checkpoint. Fresh full, installed/browser/rehearsal,
four-seat review and one-shot operational proof remain required. These counts
and historical reports do not grant acceptance to later candidate bytes.

### Second PREP Repair Checkpoint

Candidate `765f390` is also rejected. Its installed PMCP/offline/rehearsal and
eight actual admin/Inspector browser goals passed, but the broad local suite
found seven stale fixtures/assertions. Independent review identified unbounded
Release/TAR restores, stale-owner failure-state writes, partial watcher-startup
cleanup and ignored-file incremental failures. Six new ownership/policy
counterexamples failed before repair; one rename-out control already passed.

Repairs now bound Release metadata/assets and TAR expansion, reap download
children, clean fresh failed restores, atomically condition failure writes on
registration/generation ownership, drain partial watcher startup and reconcile
incremental changes against the admitted committed snapshot. Removed the dead
FTS path-as-ID update. The seven fixture/assertion corrections preserve enforce
mode and stable-tag publication gates. Focused checks: 74 passed; broader Git,
registry, reconciliation and release regression checks: 190 passed.

Sol's signing-storage allegation is not supported by the pinned action:
`create-storage-record` controls OCI inventory only. The action invokes the
attestation library without `skipWrite`, and its pinned compiled implementation
stores the bundle through the GitHub attestation API. Preserve this disposition
for independent reviewer reconciliation; no signing workflow waiver or dispatch.

All four `765f390` reports are preserved under
`.phase-loop/runs/v13-PREP-panel-repairs-20260917/panel/`. Fable and Gemini
returned AGREE, Sol DISAGREE and Grok PARTIALLY AGREE. Access auditing found
coverage gaps; none is final-candidate acceptance. The repaired source requires
new full/installed/UI checks, complete four-seat coverage and reconciliation.
Both approved one-shot effects remain unused. No merge or publication occurred.

### Third PREP Repair Checkpoint

Candidate `d748fcc` passed all eleven stamped commands, locked refresh and
315 phase tests. Broad offline: 3506 passed, 150 skipped, 31 deselected;
separate Git manager: 140 passed. Qdrant file/server, installed wheel, container,
PMCP rehearsal and all eight interactive admin/Inspector goals passed. These
receipts remain historical evidence, not final acceptance of later repairs.

The first bounded review batches found additional defects. Sol reported a
cleanup-exception watchdog gap, stale upload lifecycle writes, partial legacy
installs and unbounded discovery/upload subprocesses. Five counterexamples
failed as expected, including a real STDIO process that retained a non-daemon
thread after cleanup failed. Fable also identified dropped semantic failure
markers in single-file HTTP reindex. The repair preserves those markers, drains
independent dispatcher owners, retains the hard-exit safeguard on failures,
conditions delayed artifact state on registration/generation/commit, publishes
validated lexical restores atomically and bounds listing/upload commands.

Initial focused verification passed 141 tests. The expanded regression group,
including record-count, expired-deadline, HTTP and real shutdown controls, passed
285 tests. Known integer schema versions now follow the same normalization as
identity validation. A legacy signed-upload fixture initially mocked the old
subprocess boundary and attempted failing `gh` calls to `synthetic/example`;
it now mocks the bounded helper and explicitly refuses real subprocesses.
No successful release effect was reported by that failed test.

The downstream SHIP plan is now materialized before the candidate freeze and
passes structural validation with one serial lane and no warnings. It requires
accepted external PREP evidence, guarded merge, clean equal-tree preflight,
one dispatch and delivered artifact/UI acceptance. It is not execution approval
before PREP, and neither SHIP nor publication has started.

Reports and access audits are preserved under
`.phase-loop/runs/v13-PREP-d748fcc-20260917/panel/`. Actual first-batch complete
diff reads: Fable 13, Sol 8 conservatively, Grok 15 and Gemini 20. Fable's final
report did not end with the required standalone verdict, so its TUI driver
timed out after the completed message; its report is diagnostic only. Gemini's
command/search attempts were denied and it returned no final report. A bounded
same-ID follow-up reported no retained session context, not an approval or
provider refusal. These attempts remain preserved; missing coverage and final
verdicts cannot be inferred from successful CLI exit codes.

No later batch or whole-candidate acceptance is claimed. Both renewed one-shot
allowances remain unused; no merge, publication or issue closure occurred.

## PILOT Accepted

Source `366f6bca7765d545498f41b02014ae8ba105d2e2` passed all 13 installed
offline goals, eight actual Inspector/admin browser goals and ten live workflow
checks. The bounded local run used 24267 conservative input units across 82
requests in 44.579 seconds. Warm contention p95: symbol 74.903ms, lexical
94.606ms, semantic 470.511ms, within the frozen 100/500ms limits. Forty samples
per class included 26/22/26 successful cross-repository contention observations.
Live peak RSS was 430.75MiB; shutdown was at most 2.171 seconds, with no survivors.

The embedding endpoint reported Qwen/Qwen3-Embedding-8B and dimension 4096;
local enrichment reported cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit. Immutable model
revision remains unreported. Final corpus/commit/profile/point-set provenance
verified for both repositories. Multiple SQLite mappings may share a vector
point; a RED regression led to recording mapping and unique-point counts
separately before the successful fresh rehearsal and live run.

The complete standalone gate passed all 15 command nodes, locked refresh and
558 phase tests. Broad baseline: 3308 passed, 150 skipped, 31 deselected; Git
manager: 140 passed separately; Qdrant: 19 passed per mode; actual installed
wheel and non-root container workflows passed. An earlier attempt was
interrupted by SIGTERM, with origin unknown. Its owned synthetic container was
stopped, partial evidence preserved and a fresh observed gate passed in full.

Post-live read-only verification passed six commands and all 558 phase tests;
both archived and canonical ledger bytes were unchanged. Canonical allowance
root: `.phase-loop/runs/v13-PILOT-allowance`. Never reset it or automatically
repeat inference. Proof paths, hashes and limits are in the PILOT receipt and
`docs/operations/v13-pmcp-pilot.md`.

This is controlled-pilot acceptance, not fleet indexing, broad retrieval
quality, publication or all-platform support. PREP/SHIP remain outstanding.
The roadmap is unchanged, and its planning votes are not implementation votes.

## PILOT Earlier Checkpoint

The installed candidate `cc795c88cfe48e558a037123fb54a9beb2831dba` passed
all 13 offline PMCP goals and the actual Inspector/admin browser workflows:
two-repository queries, ready no-match, sibling refusal, admin reindex, and
disconnect/reconnect. Browser services stopped within 1.12 seconds with no
surviving children; recorded peak RSS was 1821.67 MiB. The Inspector had no
console errors before teardown; admin's expected sibling refusal produced HTTP
503. Two console messages appeared during intentional service teardown and
their details were not retained. These are bounded diagnostic observations,
not fleet or live-inference acceptance.

Its standalone baseline passed the local gate, non-root container, 19 Qdrant
controls per mode, 140 Git manager tests, 3279 broad offline tests (150 skipped,
31 deselected), and 529 phase tests. The overall artifact is rejected because
the formatting selection incorrectly included the immutable audit-input Python
file. That input remains unchanged; executable source/test formatting is the
correct scope. Evidence is preserved under
`.phase-loop/runs/v13-PILOT-cc795c88cfe4/offline-verification-resolved/`.

A separate RED counterexample demonstrated that hash-valid placeholders could
pass saved live-result validation without actual ledger/provenance records.
The repair reopens archived SQLite read-only, compares durable accounting and
request-class envelopes, reconstructs all 120 measured query observations and
contention counts, and checks workload, provider/revision, corpus and point-set
bindings. The driver archives those inputs before producing a final receipt.
All 96 focused budget/receipt tests pass, including inconsistent-record controls
and byte-preservation checks. A fresh candidate rehearsal and complete evidence
run are required before PILOT acceptance.

At that earlier checkpoint no live endpoint had been contacted and the actual
allowance had not been initialized. Its canonical root was fixed as
`.phase-loop/runs/v13-PILOT-allowance`;
100000 cumulative units, 900 seconds from first admission and concurrency one
remain unchanged. No threshold change, additional signing dispatch, version
bump, final code panel, merge, publication or fleet indexing has occurred.

## STATE Implementation History

The local implementation adds durable reload/mutate/fsync registry transactions,
registration identities and generation publication, cross-process writer locks,
generation-specific rebuild files, current-context query guards, draining pools,
watcher reconciliation and generation/profile/content-aware cache identities.
Scoped Python/STDIO/HTTP/task reindex uses a durable pending fence. Exceptions and
unclean outcomes cannot publish a successful generation. Active SQLite sidecars
are retained, including after failed force-full attempts; automatic destructive
rollback is removed.

Focused controls include actual spawned writers, an external reader holding an
old SQLite transaction during publication, a publisher killed before provenance,
constructor/shutdown races, external registration changes, nested/cancelled pool
borrows, real query-cache hits across generation changes, and scoped write fences.
The first broad offline run had 3,010 passes and two test assumptions to update.
Those assumptions were corrected; the latest registry/manager/watcher group had
216 passes and the new cache/mutation boundary group had 42 passes. These are
development results, not sealed exact-candidate acceptance. The next broad run
had 3,017 passes and seven failures from lightweight contexts lacking the new
generation property. A shared store-based identity preserves that compatibility;
105 targeted retrieval/reranker/state tests now pass. The local `make agent-gate`
also passes, including installed-wheel verification and 265 production/readiness
tests. Final stamped full-suite verification is still required.

The stamped `112c9e0` attempt passed the local gate and expanded phase suite but
is not accepted: the broad run had 3,023 passes, 153 skips, 31 deselections and
one older Cohere cache test that expected reuse without generation identity.
The test now covers both bound and unbound candidates, retaining metadata and
checking actual provider call counts. Its focused group passed 46 tests with
seven skips. The original failed evidence remains preserved; all original
stamped checks must pass on the repaired candidate before STATE closes.

DATA must implement staged vector/artifact restore and semantic handle retirement.
Until then, unsafe legacy extraction into the active directory is disabled and
semantic cache binding changes return unavailable without closing borrowed
handles. SAFETY retains ownership of timed-out worker termination. No live index,
inference, browser, final code-panel, version bump or publication is claimed.

## STATE Accepted

Candidate `645421f35f4f17e38a9090b0f2d6bc408568fb22` passed all seven stamped
commands, the locked environment refresh and 433 expanded phase tests. The
broad offline suite passed 3,025 tests, with 153 skips and 31 deselections.
The boundary group passed 45 tests. Local gate groups passed 51, 38, 117 and
265 tests; the independently installed wheel completed two real SDK sessions.
The standalone artifact validator returned `ok=true` with no findings.

The accepted receipt binds the exact source/tree, plan, wheel and verification
hashes. The prior rejected run remains intact. Only this bounded state contract
is accepted: SAFETY/DATA/PILOT/PREP/SHIP work and their gates remain outstanding.
Live GitHub check found no open Code-Index-MCP issues; findings remain roadmap
items. Draft Code-Index-MCP#97 is open and has not been merged.

## SAFETY Implementation

Artifact verification now checks trusted policy before extraction/publication,
preserves prepared bytes, and consumes supported GitHub OIDC bundles. The single
approved digest-only signing job succeeded in seven seconds on source `7251903`;
the image job was skipped. Local verification accepted the synthetic archive and
rejected seven negative controls. The first CLI verification exposed incompatible
flags; the repaired invocation binds the exact workflow through certificate
identity. No additional signing job was dispatched and no archive was uploaded.
Metadata-only evidence is in `docs/validation/v13/SAFETY-signing.json`.

Supported filesystem and SQLite capability forms are guarded, with explicit
cooperative rather than hostile-code containment limits. STDIO signals and EOF
share an awaited lifetime owner, sandbox transport deadlines reap workers, and
timed-out mutation threads retain ownership until drained or service fail-stop.
Metrics have loopback ownership and socket release; forwarded HTTP identity
requires trusted peers. Normal diagnostics omit query and exception content.

Development checks passed 185 artifact/capability cases and the expanded focused
lifecycle groups. An independently installed core wheel passed two SDK sessions
and six lifecycle cases, each with a real plugin child and no surviving child.
Normal exits took under one second; the admitted long reindex failed closed at
the 15-second service deadline. These diagnostic results do not close SAFETY:
the final candidate must pass all stamped commands, including updated content
sentinels, crypto re-verification and the non-root container/restart checks.

The first stamped SAFETY candidate `a23d372` is rejected, with all evidence
preserved under `.phase-loop/runs/v13-SAFETY-20260911-a23d372/`. Its 84 focused
tests, signing recheck, local gate, installed wheel, 140 Git manager tests and
214 phase tests passed. The broad suite had 2,928 passes, eight failures,
150 skips and 31 deselections. The container restart probe sent a JSON refresh
token to the existing query-parameter endpoint and received 422 instead of
exercising session rejection. No container acceptance was granted.

The broad failures exposed two malformed structured-state logging references,
stale argument-logging/singleton-reset expectations, a missing historical docs
link and a metrics test leaking its replacement exporter. Those are repaired;
177 focused tests pass. Additional privacy controls first reproduced nine
failures covering legacy symbol search, summaries, transport logs and background
exceptions. The repairs also remove HTTP access-query strings, preserve actual
socket peers in the container, and cover malformed SDK input. The expanded
installed probes and a new complete stamped run remain required.

### Accepted SAFETY Candidate

The complete replacement run on `b99e754` passed all ten commands, locked
environment refresh and 223 phase tests. Focused safety: 93 passed; Git
manager: 140 passed; broad offline: 2,944 passed, 150 skipped, 31 deselected.
Local gate, actual wheel, configured non-root container and signing recheck
passed. Both installed runtimes exercised six lifecycle cases with real plugin
children and no survivors; container HTTP restart/proxy/privacy controls passed.
The separate fixture-cleanup failure was repaired and the full command rerun.

The independent evidence validator returned `ok=true` with no findings.
`docs/validation/v13/SAFETY.json` binds exact source, plan, wheel, container,
signing and verification hashes and emits IF-0-SAFETY-1. The immutable roadmap
is unchanged. DATA is next; PILOT still owes the frozen performance target,
live inference, PMCP and browser proof. No version bump, final code panel,
merge or publication has occurred.

## DATA Candidate

Generation-scoped semantic leases, acknowledged paginated Qdrant maintenance,
per-batch/restart provenance, retained-row SQLite snapshots, committed-input
reconciliation and verified staged artifact restore are implemented. Export
streams mapped portable vectors; it does not copy live Qdrant files. Query
surfaces recheck live Git and current generation, including SHA-256 repositories,
sibling worktrees, no-match and mid-query replacement. Source filters match and
rank before limiting. Legacy cross-repository semantic mode refuses unsupported
requests; owned Python client resources close explicitly.

Caller integration now uses registered origins and generations, records actual
publication outcomes, preserves local-only indexing, and counts dispatcher-owned
rows without importing unfiltered working-tree files. Async reindex recovery
retains thread ownership without blocking signal handling. Actual `master`
branch identity is preserved. Tests now isolate both the registry and index root.
An earlier rejected gate exposed default host-registry metadata through a legacy
fixture; no fleet indexing was requested, and that run is not isolation evidence.

Development checks include 151 branch/HTTP/query controls, 67 storage/export
controls and 156 repaired Git/reindex fixture controls. The third broad diagnostic
run passed 3,129 tests with two incomplete SQL-count mocks, 150 skips and 31
deselections. Its corresponding local gate found a fixture claiming a different
branch without switching Git. All three fixture defects were corrected and the
156-test group passed. These overlapping counts are not summed or accepted as a
final gate. Earlier rejected diagnostic logs remain under the allowed DATA paths.

The actual installed wheel and non-root image passed Python query, STDIO/HTTP
restart and lifecycle probes. The in-flight fail-stop still takes about 15 seconds;
PILOT must meet the frozen five-second threshold. The synthetic offline estimate
is 79,360 input-token upper-bound units including reserved retries, with 20,640
remaining under the owner's cap; no inference requests have been made.

Next: seal a source candidate, rerun every original phase command through the
verification helper, and produce DATA acceptance only if all gates pass. PMCP,
browser, live inference, final four-seat review, version bump and SHIP remain
pending. No extra OIDC job was dispatched and the roadmap bytes are unchanged.

### DATA Acceptance Repair

Candidate `dd0c763` passed fourteen stamped commands, locked refresh and 358
phase tests. Broad offline: 3,135 passed, 150 skipped, 31 deselected; separate
Git manager: 140 passed. Wheel, non-root container and both Qdrant modes passed.
That run is preserved but rejected for acceptance: final source review found
C18 semantic source filters still returned lexical FTS results.

Four dispatcher regressions reproduced missing semantic matches and silent
lexical success when the semantic provider was unavailable or failed. The
repair selects all matching SQLite source identities and applies them inside
Qdrant before rank/limit, retaining split chunks and excluding deleted/sentinel
points. Five new vector controls pass locally; all fifteen maintenance/filter
controls pass on the pinned disposable server. Eighteen source-filter/history
controls pass with real SQLite and file-backed vectors. No live inference.

The expanded candidate `c0713a7` also fixed generation-aware semantic readiness,
signed SQLite/Qdrant point IDs and bound standalone manager stores. Its wheel,
container, 73 vector/provenance tests, 19 file/server controls per mode and 140
Git manager tests passed. Its broad run failed six tests (3,144 passed, 150
skipped, 31 deselected), and the phase suite failed three (374 passed).
That receipt is rejected, not accepted by its other successful commands.

The shared synthetic fixture committed live .mcp-index WAL/SHM files via its
blanket Git add. Closing pooled handles correctly changed those tracked files
and tripped the final dirty-source fence. The fixture now locally excludes its
runtime directory; a new test checks it never stages generation files. All 37
selected reconciliation/watcher tests pass, with two benchmark cases deselected.
No production fence was relaxed. Another complete exact-candidate run is required.

### DATA Accepted

Source `668bf754d1728d07e113c8560acb6e5cf79a9b3f` passed fourteen commands,
locked environment refresh and 378 phase tests. Broad offline: 3,151 passed,
150 skipped, 31 deselected. Separate Git manager: 140 passed. Real Qdrant
file/server nodes each passed 19 controls; wheel and non-root image passed
actual query/restart/privacy and six lifecycle cases, with no surviving children.
The independent validator returned `ok=true`, no findings or diagnostics.

The DATA receipt binds exact source/tree, plan, contract, wheel, image and
verification hashes, records all four ECs and produces IF-0-DATA-1. Prior
rejected attempts remain preserved. PILOT now owns installed PMCP, interactive
browser and budgeted local inference acceptance, including the still-unmet
five-second in-flight shutdown threshold. No version bump, final code panel,
merge, publication or extra signing job has occurred.
All original phase gates must pass again on the repaired committed candidate.

Expanded production semantic probes also reproduced readiness checking the
legacy metadata/collection instead of the generation owner, and unsigned
hash-derived point IDs overflowing SQLite. Readiness now consumes the owner's
pure generation locator; new vector IDs fit positive signed 63-bit links while
source chunk IDs remain unchanged. Boundary roundtrips pass in both SQLite and
real file-backed Qdrant. Public semantic rebuild/restore/restart verification is
passing through the real Python client and STDIO/HTTP handlers. Missing or
incomplete generation metadata refuses readiness despite legacy root metadata.
The standalone Git manager now reuses generation-bound pooled stores instead
of comparing the Python identities of separate registry snapshots. This exposed
one test hashing the pre-checkpoint main database without its committed WAL;
its setup now checkpoints before the byte-preservation comparison.
All 140 Git manager tests pass. The disposable server now passes 19 explicit
maintenance, filtered-ranking and signed-ID controls. These are diagnostic
results, not phase acceptance; the repaired source still needs stamped gates.

### PREP BAML v1 Reconciliation — 2026-09-28

Code-Index-MCP#99 merged while PREP was open. The 1.4.1 candidate now includes
the BAML v1 dependency and generated client reconciliation, source-bound wheel
audit, Qdrant credential handling, and summarization coverage. The accepted
historical FREEZE bytes and original PILOT ledger remain untouched. The
replacement 100,000-unit inference allowance and one five-minute signing-only
dispatch remain unconsumed.

Pre-review source `6f60a8e` passed its protected agent and Docker CI gates. An
installed wheel on display passed 13 offline, 10 loopback rehearsal and eight
interactive admin/Inspector browser goals. The three measured peak process
totals were 486, 1,131 and 934 MiB, respectively; each run reported zero
surviving children. A Python-only browser plugin allowlist plus fast startup
kept the admin fixture within the frozen 2,048 MiB cap. Qdrant file and
host-network server modes each passed 19 selected controls. The separate Git
integration suite passed nine tests. The shared dev0 broad pytest run ended
without a summary under memory pressure. The display run finished with 3,895
passed, 152 skipped, 31 deselected and one failed: a DATA test retained the
old hard-coded pilot estimate of 88,084 units after the approved envelope was
reduced to 87,138. The assertion is corrected and its focused test passes;
the full gate must run again. These are diagnostic checks on a
pre-documentation commit, not the final exact-candidate receipt.

PREP remains blocked until the documented final candidate passes all gates,
four independent exact-model reviews, the bounded live and signing proofs,
four cross-model reconciliations, and the strict evidence reducer. The draft
Code-Index-MCP#97 has not been merged or published.

The first four-seat diagnostic review of `6fa1cb3` found that the canonical
support matrix still claimed BAML 0.221.0 while the locked generator and
runtime are 0.20.1. That candidate is rejected. The matrix and its contract
test are corrected for a new candidate; the completed diagnostic reports
cannot serve as final approvals. No live or signing allowance was consumed.

The next exact-head candidate, `8b10056`, passed the protected agent and Alpha
Docker gates. Its display broad suite passed 3,897 tests (151 skipped, 31
deselected); the separate Git suite passed nine. Installed wheel offline,
loopback rehearsal and interactive browser checks passed 13, 10 and eight
goals respectively with zero surviving children. Qdrant file and server modes
each passed 19 cases. These results are diagnostic because the second panel's
first cohort found four pilot-evidence defects: prepared runtime identity was
not fully bound at reuse, collection provenance did not match the selected
profile and provider revision, browser goal flags could be backed by fabricated
rows and blank images, and a failed Inspector stop could skip admin cleanup.
`8b10056` is rejected for live admission. The repair worktree now binds the
prepared command and executable, checks profile and revision provenance,
requires structured browser observations and nonblank screenshots, and
attempts every browser process stop. Targeted unit tests pass; exact-head
gates and final four-seat review remain pending. The original ledger and both
one-shot allowances remain untouched.

### PREP Installed Runtime Repair Checkpoint — 2026-09-28

Draft Code-Index-MCP#97 reached `2d49b4b` after reconciling Sol's full-review
findings: the Docker launchers now bind and register the mounted workspace,
Qdrant mutations require completed writes and invalidate provenance before
incremental changes, and the legacy image signer checks the released digest
against the protected source commit and tree. The Unix launcher indexed a
private synthetic checkout and returned the expected symbol through both
STDIO query tools after a new container started. The protected Agent Gate and
Docker smoke passed; local BAML regeneration, installed PMCP
prepare/offline/rehearsal, and Qdrant file/server checks passed. The broad
suite and complete independent review of that commit are still in progress.

A Gemini diagnostic of the repair delta found that a host-UID container could
try to write model caches under unwritable `/app`; its home is now the writable
repository-scoped registry mount. Both installers explicitly bind the same
registry path, and tests check each generated launcher invocation. This later
source change requires a new exact-head gate and review. Fable's first-party
attempt timed out and Grok's CLI returned HTTP 402; replacement seats require
owner approval under the PREP plan. No live inference or signing allowance has
been consumed, and PREP remains blocked.

Sol's full review of `2d49b4b` identified two further code blockers. The
installed Docker launcher could not follow a linked worktree's `.git` pointer
outside `/workspace`; batch semantic indexing could publish a receipt for only
the selected files while older collection points remained. The subsequent
candidate mounts the Git common directory read-only and supplies a
container-relative worktree pointer on Unix and Windows. A real linked
synthetic worktree now passes installed-image registration, sync, STDIO
`search_code`, and `symbol_lookup`. Batch indexing invalidates prior
collection provenance before writes and only stamps its own receipt when the
collection was empty before the batch; staged publication still verifies and
stamps the complete generation. Focused tests pass (65). Qdrant file mode
passes 19 controls. These repairs require another exact-head gate and review;
the PR remains draft and both one-shot allowances remain unconsumed.

The exact `d9c1d66` full suite passed 3,974 tests (128 skipped, 38 deselected,
55.04% coverage), with protected Agent Gate and Docker CI, installed PMCP
prepare/offline/rehearsal, Qdrant file/server (19 each), and nonroot container
smoke passing. The first display browser interaction completed ten admin and
Inspector observations, but its admin screenshot exposed Swagger's temporary
authorization header; that capture is excluded from acceptance evidence.
The exact-model Sol review then withheld code approval: inherited Git control
variables could block worktree probing, and the legacy image signer could not
sign the historical release its workflow advertised. The next candidate
clears those variables and binds historical signing to the published tag's
protected-main ancestor, source tree, version files, image digest and revision.
It requires a fresh exact-head gate, browser receipt and independent review.
No one-shot inference or signing allowance has been consumed.

The exact-model Sol follow-up on `9bc7545` accepted the historical signer
repair but found that `GIT_OBJECT_DIRECTORY` could still poison both Docker
launcher worktree probes. The next candidate clears Git's complete
`rev-parse --local-env-vars` list before those probes and avoids reusing
`GIT_DIR` as a Windows batch output variable. Focused release metadata tests
pass, including the inherited object-directory and alternate-object-directory
cases. The `9bc7545` full suite is diagnostic for this later change; a final
exact-head suite and review are still required. No one-shot inference or
signing allowance has been consumed.

That `9bc7545` display suite ended with 3,974 passing tests and one test
fixture failure: the synthetic release tag inherited the host's Git signing
and editor configuration. The fixture now creates an explicitly unsigned,
annotated tag with a fixed message and identity. Its focused test passes; the
final candidate still needs a clean full-suite result.

### PREP Manual Review And Browser Checkpoint — 2026-09-29

The owner replaced unavailable Grok and Fable seats with Sol, Opus 5.5 through
the TUI adapter, and Gemini. Manual seats receive small file-pointer briefs.
At `4d20d01`, the serial suite passed 4,023 tests (135 skipped, 38 deselected,
55.21% coverage); protected Agent Gate and Docker smoke passed. Installed wheel,
Qdrant file/server, nonroot container, offline, and loopback rehearsal checks
passed without consuming the renewed live or signing allowances. An interactive
admin/Inspector session recorded ten observations, no page errors, eight goals,
and zero surviving children. Its browser receipt was sealed; the separate
candidate-bound verifier must be rerun on a clean matching candidate.

Broader independent reviews found two further release-upload defects: a
successful upload retained a full staging archive, and release lookup examined
only the first 100 results. `cb60628` cleans successful bundles and paginates
lookup; its focused upload suite passed 26 tests. Protected Agent Gate and
Docker smoke passed. The first broad suite on this later commit had 4,018
passing tests and six failures in fixtures that still modeled a one-page
release response. All eight affected focused cases passed after updating those
fixtures; the clean final full suite remains pending. The Windows pipe limitation remains
outside the current Linux rollout and is recorded for Windows validation.
These diagnostic passes do not constitute four complete-candidate approvals.
PREP remains unaccepted; neither one-shot allowance has been consumed, and
Code-Index-MCP#97 remains a draft.

A subsequent Sol storage review found that artifact publication leased a
semantic indexer without the repository's SQLite store, leaving the later
query lease unusable. The watcher now resolves a scoped repository context
before publication and fails closed if the owner is unavailable. Both focused
regressions pass. This source change also requires a new exact-head suite and
independent review before PREP can use either one-shot allowance.

The following runtime-lane review found that two valid reindex outputs were
outside the MCP schema, an unchanged-file request could refresh a generation
while reporting no mutation, and `/search` could return an unstructured 500
during a generation transition. The handler, task and client reports now state
the generation refresh; the schema covers both file outcomes and the task
scope refusal; `/search` checks generation state on its exception path.
Focused regression checks pass. A broad run on the prior commit had 4,024
passing tests and two failures caused by synthetic tests discovering an index
created in the checkout by another test. Those fixtures now use their own
index path and pass focused checks. Full exact-source acceptance, complete
reviews, and both bounded effects remain pending.

The exact `2d7d6c4` serial suite subsequently passed 4,028 tests (135 skipped,
38 deselected, 55.23% coverage), with protected Agent Gate, Docker, and
Qdrant file checks green. Independent runtime review then found three more
owner and memory risks: scoped mutation lacked an owner fence, a stale file
watcher could adopt a replacement registration, and a sweeper read admitted
large source files in one allocation. The local candidate now fences both
owner paths and hashes sweep inputs in bounded chunks; focused race and
watcher checks pass. An independent storage review also found full generation
summary retention accepted stale prompt fingerprints and non-authoritative
rows. Retention and strict summary completion now require an authoritative
summary matching the active profile and prompt fingerprint. Focused storage,
summarization and migration checks pass after synthetic fixture alignment.
These repairs have not yet passed an exact-head full suite or four complete
independent code reviews. PREP stays unaccepted; neither bounded live allowance
has been used, and Code-Index-MCP#97 stays draft.

The exact `38163b7` serial suite passed 4,033 tests (135 skipped, 40
deselected, 55.28% coverage); protected Agent Gate, Docker, Qdrant server and
installed wheel/nonroot container smoke passed. Opus's exact-candidate read
found that scoped staged reindex could replace a strict missing-summary count
with a looser count and then embed stale text. Gemini's partial storage read
found semantic backend construction under a registry-wide lock. The next
candidate aligns summary selection, completion and vector consumption with
the active fingerprint, and constructs semantic backends under per-repository
locks with an eviction fence. Focused checks pass; the new source still needs
an exact-head full suite, installed/browser validation and complete independent
reviews. The Gemini full-candidate pass reported partial coverage and is
`UNVERIFIED`; it is not counted as approval. Both bounded live allowances
remain unused and Code-Index-MCP#97 remains draft.

The exact `bbd74be` serial suite passed 4,040 tests (135 skipped, 40
deselected, 55.26% coverage), with both protected CI checks green. Opus's
file-pointer delta review confirmed its scoped-summary blocker is closed, but
did not claim full-candidate coverage. The two Sol exact-candidate reads of
`38163b7` identified an older-schema registered restore gap, stale summary
readiness, an incorrect published-index status probe, and dirty-worktree
sweep noise. The local follow-up upgrades an isolated artifact copy before
restore, checks summary authority and the active fingerprint for readiness,
reports the registered generation path, and suppresses sweep drift on dirty
tracked worktrees. Focused controls and 317 surrounding tests pass. The
follow-up source is not yet exact-head accepted or fully reviewed. Gemini's
small delta batches are diagnostic only. PREP remains unaccepted, both bounded
effects are unused, and Code-Index-MCP#97 remains draft.

The exact `d1a518c` serial suite passed 4,047 tests (135 skipped, 40
deselected, 55.28% coverage). Protected Agent Gate and Docker, both Qdrant
modes, and installed wheel/nonroot container smoke passed. The new Sol 6 and
Sol 5.6 complete-candidate reads found a nullable-authority gap in strict
summary predicates; Sol 6 also found that summary-only refresh could leave
old vector links ready. Sol 5.6 found a semantic constructor shutdown race
and raw default-profile alias use in summary writers. Opus found no blocker in
its inspected paths but withheld full approval for remaining coverage gaps;
Gemini's small file-pointer batches remain diagnostic. The local repair uses
null-safe authority checks, invalidates vector links with durable deletion
debt when a summary changes, waits for in-flight semantic constructors at
shutdown, and resolves the default profile consistently. Focused and nearby
regressions pass, but the repaired source still needs an exact-head full suite
and four complete independent code approvals. PREP remains unaccepted, both
one-shot allowances are unused, and Code-Index-MCP#97 remains draft.

The first installed-wheel smoke on `30c613b` failed in the clean installed
environment because the checkout's default profile YAML is absent there; the
new profile resolver rejected the built-in `oss_high` default before a lexical
rebuild. The 30c613b full suite was stopped after this exact-source blocker
was found. A corrected wheel/STDIO smoke then passed in local scratch. Sol 6,
Sol 5.6 and Opus independently found that synchronous summary writes still
used the raw profile alias, and the two Sol reads found a summary/vector race;
Sol 6 also found derived `:part:` vectors left linked after summary refresh.
The next local candidate resolves the alias in all discovered writer and
entrypoint paths, invalidates source and derived links, and admits new vector
links only when the source summaries still match the embedding input in one
SQLite transaction. Constructor shutdown now drains other owners even if one
close fails. New focused regressions cover those paths. This source still
needs exact-head full, installed, Qdrant, browser and independent review gates.
PREP remains unaccepted, both one-shot allowances are unused, and
Code-Index-MCP#97 remains draft.

The exact `61e89a7` serial suite passed 4,055 tests (135 skipped, 40
deselected, 55.32% coverage); protected Agent Gate and Docker, both Qdrant
modes, and installed wheel/nonroot container smoke passed. Opus gave a
whole-candidate `AGREE` code verdict. Sol 6 and Sol 5.6 each found an
overlapping-build race: an older vector write could overwrite a newer
admitted Qdrant point because the point ID excluded summary content. Sol 6
also found that split embedding units omitted the authoritative summary.
The local follow-up derives point IDs from embedding input and the file
summary snapshot, records replaced point IDs for durable cleanup, carries
summary text into every split unit, and begins summary writes with an
immediate SQLite transaction. Focused controls pass; this source needs a new
exact-head suite and independent review. A first PMCP prepare attempt for
61e89a7 timed out installing its isolated wheel after 300 seconds while
container smoke was running; its failed scratch is retained for diagnosis.
No live pilot or signing allowance was consumed. PREP stays unaccepted and
Code-Index-MCP#97 stays draft.

The exact `3354ff0` serial suite passed 4,058 tests (135 skipped, 40
deselected, 54.73% coverage), and installed wheel preparation and offline
controls passed. Opus and Gemini gave whole-candidate code `AGREE` verdicts,
but Sol 6 found that very long metadata could fill a split embedding input
before its code body. The split path now caps metadata to reserve space for
the part marker and code; the focused regression requires each part's code
sentinel and passes. Sol 5.6 found that a rejected old vector could remain
query-visible until the deletion ledger drains. Semantic results with chunk
identities now require a current SQLite point link; the overlapping-build
regression keeps both remote versions present and proves only admitted points
are returned. A new exact-head suite, installed gates and independent
reviews are required. PREP remains unaccepted; the live and signing allowances
remain unused.

At `85302bc`, Sol 6 found that an oversized individual source line still
lost its tail during embedding and that stale results could consume Qdrant's
top-k limit before live-link filtering. Sol 5.6 independently confirmed the
ranking gap. The local follow-up slices every oversized code line into
complete parts and pages Qdrant results until enough admitted hits are
collected or candidates are exhausted. Focused regressions now verify full
code coverage and a higher-ranked stale hit above a live hit. The exact
`85302bc` suite and file-mode Qdrant proof passed, but a PMCP prepare retry
timed out during isolated installation and a local Agent Gate setup hit a
workspace cache extraction error; protected CI Agent Gate passed. The source
fix needs new exact-head gates and all four complete reviews. PREP and both
one-shot allowances remain untouched.

The exact `7393388` run exposed an offset-unaware Qdrant test stub in
`test_semantic_query_results_include_stable_metadata`; the focused test
reproduced its failure, and the stub now pages like the client API. Installed
wheel preparation, offline checks, synthetic rehearsal, and the local Agent
Gate with the SHA-verified BAML 0.20.1 toolchain passed. A concurrent file-mode
Qdrant proof hit its 300-second test subprocess timeout and needs a quiet
rerun. Sol 6 withheld code approval for the stub failure; Opus approved the
production fix. All exact-head gates and four reviews must be repeated for
the next commit before either one-shot allowance is used.

At `cddde94`, Sol 6 found no code blocker but withheld full approval for two
untested paths. The overlapping-build regression now checks both Qdrant
`search` and current-client `query_points` pagination with a stale hit ranked
above a live hit. A registered-restore fixture now commits populated legacy
files and schema-3/4 code chunks before attempting restore. With the installed
v4 chunk-identity scheme, schema-3/4 artifacts refuse restoration without
changing the published generation. Under a simulated compatible legacy
scheme, populated schema-3/4 artifacts restore; the schema-1 artifact also
upgrades. Focused
tests pass. The current exact-head suite and all independent reviews must be
rerun after this test-only commit; PREP remains unaccepted and both one-shot
allowances remain unused.
