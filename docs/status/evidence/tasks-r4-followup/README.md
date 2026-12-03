# TASKS R4 evidence follow-up

PR #175 landed at `cb3436b130a93ffa17b5bc546627367582930f21` with the same
Git tree as qualified head `53904d12a1e6e7852c93a02392c1c479aa1f3f29`.
R4 acceptance, runtime landing and all seven scoped EC determinations stand.
PR #176 landed the evidence repair. The [owner’s X2 decision](#owner-x2-disposition) records TASKS exit and the case-ID freeze. [Landed PR and original ledger](https://github.com/Consiliency/Code-Index-MCP/pull/175#december-3-tasks-budget-and-index-qualification)

## Offline implementation reseal

The [new dated implementation seal](reseal-entry.json) supersedes the
[13:11:14Z implementation entry](ledger-entry.json), whose referenced
files are preserved at [the prior head](https://github.com/Consiliency/Code-Index-MCP/tree/75cd43c1441e7ce99df2248c22782053f1fdf289/docs/status/evidence/tasks-r4-followup).
The new seal binds the [case index](task-case-index.json), [outcomes](task-outcomes.json),
[offline replay](replay.json), [expiry receipt](task-expiry-wire.json) and
[supplemental controls](followup-controls.json).

Run 47100736595, job 144233492345 and artifact 15718806012 supplied the original
2,937,576-byte ZIP. Its manifest binds 82 members. All 432 runtime files matched
the wheel, private installation and landed source. All 279 hosted nodes passed
setup, call and teardown. The serial offline replay substitutes unavailable
runner-private manifest, gateway and entrypoint locators and their retained
digests. It loads the catalog from the authenticated wheel. The 373 TOOLS rows
contain 368 equal rows and five approved November forbidden-augmentation
changes to `-32601`. The 29 historical controls and the supplemental controls
rejected with byte-identical restores. Historical replay verified without expiry.
Final verification required the expiry receipt and its ledger digest even when
the historical rows were regenerated. [Hosted run](https://github.com/Consiliency/Code-Index-MCP/actions/runs/47100736595)

## Signed witnesses and attribution

- EC-TASKS-6 binds the seven raw November safe-error data variants separately
  from the packaged PMCP checkpoint `gated/safe_fault_result`. The hosted
  reverse interleave uses two reindex tasks with distinct safe errors and
  retrieves them in reverse order while presenting conflicting metadata.
  `params.taskId` controls retrieval. EC-TASKS-7 separately binds
  `[waiting-writer]` and `[late-finalizer]` at the real-writer storage tier.
- EC-TASKS-3 binds the real-store summary `[writer-busy]`,
  `[rebuild-fenced]` and `[zero-work]` separately from the injected paired
  failures and attempted-missing counter. The storage rows name their four
  observer roles. Zero work joins the frozen `tools.write_summaries.sync.zero_work`
  comparator. All 44 prior storage role IDs are retained.
- Directory reindex and SQLite-locked summaries record `worker_error` for
  the cause and `dispatch_error` for the generic wire shape. Each cause
  row points to its exact November dispatch projection and each projection
  links its ordinary request. The SQLite-locked pair injects
  `ComprehensiveChunkWriter.can_summarize`. Busy and file reindex pairs
  return `reindex_failed` with `mutation_performed=false` and have no
  frozen parity. Staged failures retain their existing scope. The packaged
  failed-result comparator retains its separate direct requests 21–24.
- The canonical reindex lock routes file scope to `reindex_failed` and
  directory scope to `Tool execution failed: reindex`. Whole-repository
  task scope and path, selection and readiness guards can refuse before
  admission. A path race can reach the post-admission
  `path_outside_selected_repository` branch, which remains an evidence gap.
  Reachable reindex zero work retains its retrieval evidence gap.
- Packaged reindex capacity is `sessions.capacity.correlation.capacity`,
  gateway 274 / backend 263, egress `capacity=true`. The packaged summary
  refusal is `sessions.capacity.correlation.summary_at_capacity`, gateway
  277 / backend 266, egress `capacity=false`. It follows the pre-admission
  `can_summarize` check. With a configured writer, summary capacity is
  reachable through `TaskRuntime.run_task`. The packaged summary capacity
  witness remains an evidence gap. Reindex and the local injected-availability
  probe are shared-runtime comparators.
- List lifecycle and exhausted pagination retain distinct witnesses. Gateway
  request 15 retains its local `list_plugins` disposition and linked raw
  control. Polling retains the direct runtime and registry tier. The budget
  pairs attribute correlation and payloads to the wire client, attempts to
  the injected handler and SQLite snapshots to the independent reader.
  Admission, registry and `pmcp_local` retain their index-local scopes.
  Explicit July links on November rows are cross-era comparators.

## Correlated expiry

The sealed trace is a local implementer capture using the installed R4 wheel
and raw November transport. Request 2 admits the task, request 3 retrieves
its payload and related-task identity at 999 ms, and request 4 returns a
correlated bare `-32602` at 1000 ms. The fixture used registry bounds of
1000–5000 ms, a controlled registry clock, `HandshakeGate(secret="")`,
a deterministic `handle_reindex` worker, `dispatcher=object()`,
`sqlite_store=None` and `initialization_error=None`. It blocked outbound
sockets. The shipped 60000 ms floor and clamp retain EC-TASKS-2 registry
evidence. The [dated seal](reseal-entry.json) binds the collector SHA-256 and
the revision of the imported `_connected`, `Clock` and `assert_rpc_error`
helpers. The 13:05:32Z capture was unsealed. The coordinator reproduced the
boundary at 13:14:56Z with a distinct task identity.

## X2 disposition prepared for owner review

Both the ordinary summary handler and the task worker stop on a zero-write
pass. A call leaves eligible chunks unreached whenever persistently failing
chunks fill the next window of `min(64, limit − written)`. The mixed fixture
had three eligible chunks and a limit of two. On each route it made three
attempts on two distinct chunks, committed one summary and left one chunk
unreached. Later passes can reselect failed chunks and repeat provider work.
The correctness seat modeled approximately 33× provider attempt cost in a
pathological case per call at the injected-provider tier. No signed EC governs
cost.

At the implementation reseal, the owner decision was pending. After the
board reviews the repaired head and evidence lands, the authorized owner
can append the reviewed X2 disposition and update the compatibility pointer
to that entry. The schema pin keeps its prior attribution. The December 3
entries at 09:52:41Z, 11:15:36Z and 12:32:38Z retain their historical scopes.


## Owner X2 disposition

Recorded 2026-12-03 at 15:50:45 UTC for the project owner’s explicit approval in the T3 project thread after PR #176 landed. The owner selected the following disposition:

> Approve X2 and freeze the sealed case IDs; keep the three labels evidence-only (Recommended)

This decision accepts R4 and grants full TASKS exit at the seven independently reviewed EC scopes. Following exit, IF-0-TASKS-1 freezes the sealed case IDs. The index has 121 witness or disposition rows and 79 binding applicability requirements. `admission`, `registry` and `pmcp_local` remain evidence-only labels.

PR #175 landed the runtime at `cb3436b130a93ffa17b5bc546627367582930f21`. PR #176 landed the evidence at `04ef6d6016feab08b1348a7d9920ab0387244e49`, tree `51ead9d6d7f93275f9670d969fc3dd8ed13ed897`, identical to the reviewed head `83ac4854231cf8dcf28791096b9a07c4c987c48f`. All four reviewers approved evidence landing. Directory reindex and SQLite-locked summary dispatch-error parity with the ordinary request is qualified for November.

| Reviewed evidence | SHA-256 |
|---|---|
| Presidential decision (`president-verdict.txt`) | `1e54fa6b6c39d9ee8952f1ff0dd9c4c67e642fd0a23735816a1ac02723f21cd4` |
| [Sealed case-ID index](task-case-index.json) | `5937cd023229270ef977648e1f78c6330bf7ba8e06e8bbaad91a636e4d66e2de` |
| [Correlated expiry receipt](task-expiry-wire.json) | `f180461121ec4d9197e79e5ec7881c6c3fe98cdba40f3a430c415ece7dbb1e56` |
| [13:43:18Z implementation reseal](reseal-entry.json) | `7775dadf928c48a8ddf0ad261fd0270064e7933b419f68d1d0c2068138585542` |

Expiry was a local implementer capture, not hosted. The installed-wheel fixture used a controlled clock and 1,000–5,000 ms TTL bounds. Retrieval succeeded at 999 ms and returned a correlated `-32602` at 1,000 ms. EC-TASKS-2 registry evidence supports the shipped 60,000 ms floor.

Both summary routes stop on a zero-write pass. Persistently failing chunks can fill the next `min(64, limit − written)` window and starve later eligible chunks. With three eligible chunks, each route made three attempts on two distinct chunks, committed one and left one unreached. Later passes can repeat provider work. Roughly 33× is a modeled pathological per-call attempt cost at the injected-provider tier. No signed EC establishes a cost bound.

CLAIMS may adopt TASKS after verifying this owner entry, its compatibility pointer and the sealed evidence against the landed tree.
