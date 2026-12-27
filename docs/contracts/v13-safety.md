# V13 SAFETY Contract

Status: accepted on source `b99e754`. IF-0-SAFETY-1 is emitted by
`docs/validation/v13/SAFETY.json`, with exact source/artifact hashes and all four ECs.

## Trust And Capabilities

Archive enforcement is unconditional before extraction and direct upload.
Only trusted operator mode configuration can choose warn/skip; unknown modes
fail closed. The verifier pins the repository, exact certificate workflow/ref
identity, custom predicate and optional source digest. No token-display probe,
local signing emulation or automatic hosted signing dispatch remains.

Prepared bytes and metadata can be signed and uploaded without recompression.
Failed publication preserves local/remote evidence. The approved seven-second
synthetic signing-only job and independently rejected negative controls are
recorded in `docs/validation/v13/SAFETY-signing.json`. The predicate explicitly
states local build and operator-supplied digest, not hosted build provenance.
The pre-merge test alone trusts its exact feature-branch signer; normal runtime
trust remains main. No archive or repository source was uploaded.

Filesystem wrappers cover builtins/io/pathlib/os opens and supported descriptor
forms. SQLite read roots, readonly file URIs, dbapi2 aliases and ATTACH denial
are tested. These are cooperative guards, not hostile-code containment. The
limits and actual capability fields are in `docs/security/sandbox.md`.

## Lifetime And Exposure

POSIX STDIO uses cancellable pipe adapters with the existing MCP SDK parser and
server. EOF and signals cancel one serve scope and await one cleanup task;
repeated signals do not abandon cleanup. Watchers, background tasks and active
workers drain before storage. Worker pipe writes, partial reads and envelope
sizes are bounded. Close can interrupt an in-flight call and reaps the owned
worker process group.

Python threads are not cancellable. Deadline failure retains writer ownership
until the mutating thread settles; it never advertises timeout completion while
that worker is still running. An uncooperative STDIO operation causes the whole
owning service to exit unsuccessfully after a 3-second shutdown deadline
(plus at most one second of child reaping). A published generation that was healthy
and is untouched stays in service, judged by its own commit; otherwise the
pending-generation fence remains and a rebuild is required. The stopped build is
not successful indexing.
The installed Linux proof covers both real plugin children and an admitted
long-running reindex. Other OS lifecycle behavior is not certified by this
Linux receipt. No support-matrix expansion is implied.

Normal logs omit query/symbol/tool-argument content and raw exception payloads.
Metrics are disabled unless explicitly configured; enabled standalone metrics
bind loopback, own their socket and use the process counter registry. The HTTP
metrics route retains its separate authentication boundary.

HTTP admin remains local and ephemeral. Restart invalidates access/refresh
sessions. Only explicitly trusted proxy peers can supply forwarded identity;
the entrypoint disables implicit Uvicorn rewriting. No shared authentication,
durable identity or fleet promotion is claimed. See `docs/security/auth-boundary.md`.

## Acceptance Evidence

All ten stamped commands, locked refresh and phase suite passed. Focused:
93 tests; Git manager: 140; broad offline: 2,944 passed, 150 skipped and
31 deselected; phase suite: 223. Installed wheel and non-root container
workflows and the rechecked live-signing receipt passed. The independent
artifact validator returned no findings. The earlier failed candidate remains
preserved and rejected. At that time
DATA remained responsible for vector/artifact staging, table retention and full
query policy, PILOT for inference/browser/PMCP acceptance, PREP for the four-model
code panel and version bump, and SHIP for publication. All have since run; see
`docs/status/V13_EXECUTION.md`.
