# Code-Index-MCP Support Matrix

This matrix is the canonical support statement for published `1.6.0`
(2026-11-10 UTC), which runs on the `mcp` 2.x SDK (`mcp>=2.2,<2.4`). MCP STDIO
is the primary LLM surface and FastAPI is secondary admin. Its delivered
acceptance is partial (wheel, image, co-installs and PMCP prepare and offline
passed; PMCP rehearsal and browser not run). Published `1.5.1` caps `mcp<2`.
`1.2.0` through `1.5.0`, including `1.4.1` (2026-10-13), are yanked on PyPI:
their `mcp` requirement has no upper bound, so an install resolves `mcp` 2.x
and STDIO fails at import. The abandoned `2.x` line is yanked too.
See [release preparation and acceptance](operations/v13-release.md) for the
separate PREP and SHIP gates. Support tiers below are unchanged.

Unless a passage names a release, it describes `main`. Published `1.6.0` has no
staged-build serving, summary decisions or role search. It uses
treesitter-chunker 6.x, baml-bridge 0.23.0 and Python 3.12 or newer. Its own
matrix is in the tag `v1.6.0`.

Repository-topology support is separate from language/runtime support. The v3
public-alpha model supports many unrelated repositories on one machine, with one
registered worktree per git common directory. Only the tracked/default branch is
indexed automatically. Same-repo sibling worktrees and non-default branch
queries return `index_unavailable` with `safe_fallback: "native_search"` until
readiness remediation completes; indexed MCP results are authoritative only when
readiness is `ready`. Lexical repository readiness does not imply semantic
readiness: `semantic: true` queries additionally require summaries, vector
linkage, and profile-compatible semantic metadata.

During a staged rebuild or incremental update (Consiliency/Code-Index-MCP#145)
the published generation is never modified, so queries keep serving it while
the build's owner is alive. The owner is recorded next to the repository's
`writer.lock` (`.mcp-index/rebuild-owner.json`: pid, process start time, host,
registration and published generation); it counts as alive only while that
process still exists with the same start time on this host and holds the
writer lock. A start time that cannot be read (Linux `/proc`, otherwise
psutil) means the owner is not provably alive. While the live build targets
the checkout as it is now (HEAD equals the build's `target_commit` and the
tracked tree is clean), readiness classifies the published generation and adds
a `rebuild` object, `{"in_progress": true, "target_commit": "...",
"started_at": "..."}` (`null` otherwise; also on `get_status` repository
rows). A build that starts without a healthy index also shows it; queries then
stay refused:

| Situation during a staged build | Readiness before | Readiness now | `search_code` / `symbol_lookup` |
|---|---|---|---|
| Live owner, rebuild of the published commit (forced or repair) | `missing_provenance` | `ready` + `rebuild` | Served from the published generation, unchanged response shape |
| Live owner, indexing a newer commit | `missing_provenance` | `stale_commit` + `rebuild` | Served from the published generation; the response carries `readiness` (`state: "stale_commit"`, `last_indexed_commit`, `current_commit`, `rebuild`) and a `note`, and `search_code` returns its envelope instead of the bare list |
| Build process killed, its record shows that the published index was healthy and untouched | `missing_provenance` | Judged by its own commit: `ready` if it matches HEAD and the tracked tree is clean, otherwise `stale_commit` | Served when `ready`, otherwise `index_unavailable` |
| Owner unprovable (no record, other host, lock not held, no readable start time), or killed while the published index was not healthy | `missing_provenance` | `missing_provenance` | `index_unavailable`, `safe_fallback: "native_search"` until recovery rebuilds |
| Live owner, but HEAD moved away from the build's target, or tracked files are edited | `missing_provenance` | `missing_provenance` | `index_unavailable` |
| Live owner, but the published index was missing or not healthy when the build began, for example because its file was replaced | Its own state, such as `missing_provenance`, `missing_index` or `scheme_mismatch` | The same state + `rebuild` | `index_unavailable`; the advice is to wait |
| A sync, a `reindex` (a path or the whole repository) or an automatic update or rebuild failed, or a `reindex` task was cancelled (`partial_index_failure`), published index healthy before and untouched | `missing_provenance` | Judged by its own commit: `ready` if it matches HEAD and the tracked tree is clean, otherwise `stale_commit` | Served when `ready`, otherwise `index_unavailable` |
| Any of these failed, but the published index was not healthy before; or the index file was replaced from outside | `missing_provenance` | `missing_provenance` | `index_unavailable` |
| Only semantic work failed in a full build or a commit update | `missing_provenance` | `ready` on the new generation | Text results are served from the new generation; semantic requests are refused |
| Only semantic work failed in an update of one file or folder | `missing_provenance` | That of the published commit | Served when `ready`, otherwise `index_unavailable` |

After such a failure the build's own record stays behind and names the published
generation and its file, which that build never modified. The answer of a failed
`reindex` tool call says whether the previous index stays in service. Status keeps
showing `partial_index_failure` until a build succeeds. The next sync is a full
rebuild. While the index is `ready`, a
successful `reindex` of one path also clears the failure, without a full
rebuild. Without a matching record the index is refused, for example if the
`.mcp-index` folder is write-protected and the build could not leave one.

**Builds with semantic work.** When semantic search is enabled, a staged build
also writes summaries and vectors. If only that work fails, or the semantic
settings cannot be read, a full build or a commit update publishes its text and
records the failure in the new generation. Until the gap is filled, semantic
readiness is not `ready` and its `remediation` and `evidence.last_failure` name
the stage and error. The next commit, or `mcp-index repository sync` for that
repository (not `--all`), tries the missing work again. A retry that achieves
nothing publishes no new generation and puts the old one back into service.

Automatic syncs of the same commit only report the gap, unless they have files
to index. While no commit arrives, a server or `mcp-index repository watch
--all --daemon` that polls the branch tries again after 5 minutes, then 15 minutes, 1,
4 and 12 hours later, and stops after the fifth try. A new commit or a restart
starts the count again, and each running server counts for itself. There is no
automatic retry if the work may have ended its process, if the summary passes
ran out (`SEMANTIC_SUMMARY_PASS_BUDGET`), or while `partial_index_failure` is
shown.

**Killed builds.** The process of a build or artifact restore is provably gone
when its record is from this host and the process no longer exists, or its pid
now belongs to a process with another start time. The published generation then
stays in service if it was `ready` or `stale_commit` when the build began and
its file was not replaced. If it is current and no earlier failure is on record,
the next sync only puts it back into service.

If the process was killed during semantic work, that work may have ended it. The
next automatic build, or ordinary sync with something to index, therefore
publishes text only. The warning stands until a build publishes, also if a build
in between fails, is stopped or is killed. If the killed build's commit was
already the published one, an incremental update to the next commit does its
semantic work as usual and keeps the vectors. `mcp-index repository sync
--force-full`, also with `--all`, and any `reindex` skip the precaution; the
automatic full rebuild after a force-push does not. After a kill at any other
time, builds work as usual. With shared artifacts enabled, a sync
may first install an archive for the commit.

**Stopped builds.** A service shutdown or Ctrl+C during a build, and a restore
that fails, put a published generation that was `ready` or `stale_commit` back
into service if its file is untouched, with or without semantic search. Its own
commit decides. An earlier `partial_index_failure` stays on record. If the file
was replaced during the build, the index is refused and `last_sync_error` says so.

`stale_commit` without a live rebuild, and every other non-ready state, stay
fail-closed as before. `get_status` reports `query_status: "serving_stale"`
and lexical `available` while results come from the older published
generation. The HTTP gateway endpoints, whose bodies are bare result lists,
serve during a same-commit rebuild but keep refusing `stale_commit`. The admin
endpoints `/search/optimize` and `/search/rebuild` change only the selected
repository's published index. They write nothing and return `409` during a
same-commit rebuild, or `503` when the repository is not ready.
If a new generation is published, HEAD moves or tracked files are edited while
a query runs, the query finishes on its open connection to the old file
(retention keeps that file) and the recheck discards the result. The exception
is a build that already runs for the new HEAD: except over HTTP, the result is
then served and labelled `stale_commit`, as in the table above. After a discard,
`search_code`, `symbol_lookup`, the Python client's methods of the same names
and the HTTP `/search` and `/symbol` resolve the repository again and run the
query once more. The caller gets a result from one generation, or a refusal with the
current state. A semantic query reuses its query vector. If embedding the query
failed, or a reranking model was asked, the query is not repeated. A query that
is not repeated, or that is overtaken twice, gets `index_unavailable` with the
current readiness if it can be read; if that is `ready`, retry. The graph
endpoints refuse at once and leave the retry to the caller. Mutating tools
(`reindex`, `write_summaries`, `summarize_sample`) still require `ready`, except
that a `reindex` of the whole repository, not of a path in it, also runs in the
states a rebuild repairs, such as `stale_commit`, `missing_provenance` and
`scheme_mismatch`, unless tracked files are edited. In all these cases such a
`reindex` runs only without a task; with one it returns `code:
"task_scope_unsupported"`. The Python client's
`reindex` always requires `ready`. While `rebuild` is set and the index is
`ready`, the summary writers (`write_summaries`, including task mode, and
`summarize_sample` with `persist: true`) return `code: "rebuild_in_progress"`
instead of writing into the generation about to be replaced (retry after it
publishes). In any other state they are refused with that state.
Every summary write is also fenced at the
write itself, after the provider call: the writer takes the repository writer
lock without waiting and stores nothing for that batch unless it gets the lock
and the generation is unchanged. If a staged rebuild owns the generation (a
live owner holds the lock, or the entry is fenced or replaced) the caller gets
`rebuild_in_progress`; if another writer (a sync, or `mcp-index repository
summarize`) merely holds the lock, the caller gets a retryable `code:
"writer_busy"`. Both carry partial counts, and committed work is always kept.
Lazy summary entries from `search_code` carry the generation they were found
in: a rebuild drops them (before the provider call or at the write), while a
busy writer requeues them with backoff, at most five times; no new entries are
enqueued during a rebuild. Each served query observes `git status` once for admission and once
more, fresh, after the query; a HEAD move or newly dirty tree during the query
returns `index_unavailable` so the caller retries.

Runtime facts are grounded in `mcp_server/plugins/language_registry.py`,
`mcp_server/plugins/plugin_factory.py`, `mcp_server/plugins/plugin_set_registry.py`,
`mcp_server/plugins/sandboxed_plugin.py`, `mcp_server/cli/tool_handlers.py`,
and `mcp_server/cli/stdio_runner.py`. The canonical release-boundary and
evidence checklist is `docs/validation/ga-readiness-checklist.md`.

## Client and transport compatibility

The client/transport compatibility reducer for the current MCP surface is
`docs/status/MCP_COMPATIBILITY_EVALUATION.md`. The short version:

- Official Python MCP SDK over STDIO is the direct phase-owned verified client.
- Claude Code and other STDIO launchers are documented against the same STDIO
  contract, but MCPEVAL does not add a separate vendor-harness smoke for each
  editor.
- FastAPI remains the admin/debug HTTP surface, not the repository's MCP
  Streamable HTTP transport.
- Remote Streamable HTTP MCP remains deferred until a later roadmap phase adds
  a distinct endpoint, transport tests, and transport-specific auth.
- MCP SDK: `1.6.0`, source installs and wheels built from `main` run on the
  `mcp` 2.x SDK and require `mcp>=2.2,<2.4` (Consiliency/Code-Index-MCP#124). They install
  in the same environment as PMCP 3.x (`mcp>=2.2,<3`) and
  `phase-loop-runtime==0.7.30` with a clean `uv pip check`, so PMCP 3.x no
  longer needs a separate environment. Only mcp 2.2 and 2.3 are verified. The
  Tasks runtime depends on `Server.middleware`, which mcp marks provisional, so
  each new mcp minor must be re-tested before the cap is widened. The server
  refuses to start with a clear message if the installed mcp lacks the
  middleware contract it needs.
  Remove any `mcp<2` pin installed alongside them: it makes the install
  unresolvable. Published `1.5.1` still caps `mcp<2`, so it cannot share an
  environment with PMCP 3.x.
- Protocol revisions: the STDIO server negotiates 2024-11-05 through 2025-11-25
  through `initialize`, and 2026-07-28 through `server/discover`. The official
  Python SDK's `ClientSession`, the 1.x SDK client and the PMCP 3.x gateway
  negotiate 2025-11-25. The installed July probe used `wire-probe/0`.
  A development fixture sent `claude-code/2.1.321` metadata. Neither
  observation establishes July negotiation by a native Claude Code client
  across the 2.1 series. The July 2026 protocol models
  Tasks as an extension. This server with the locked SDK advertises no July
  Tasks extension. On handshake-era revisions it advertises Tasks and optional
  task execution for `reindex` and `write_summaries`. The locked
  `mcp==2.3.0` and `mcp-types==2.3.0` map all four
  handshake-era offers to the November 2025 methods model. Earlier Tasks
  exposure is project compatibility. The development wire tests cover
  initialize, list, ordinary call, task creation, get, list, result and cancel
  on each offer. The locked STDIO writer emits the same inventoried keys in
  the exercised variants with an injected `call_tool` fixture.
  JSON text remains decodable by a reader that predates structured results.
  The legacy task registry is process-local and bounded at 256 records by
  default. Cancellation publishes a terminal status immediately. Result
  retrieval waits for worker settlement, and the registry retains the result
  through the advertised TTL, its local retrieval floor, and any active
  result readers. A configured STDIO handshake protects all four task
  methods. July excludes the task methods before checking authentication.
  TASKS qualification distinguishes the packaged stateless summary
  refusal, disposable SQLite summary and reindex fixtures, and a test-side
  injected settled safe RPC error retrieved through PMCP 3.0.3.
  See the [TASKS qualification record](status/MCP_COMPATIBILITY_EVALUATION.md#tasks-implementation)
  for the installed consumer evidence and open combinations.
- The [WIRE proof driver](../plans/phase-plan-v14-WIRE.md) distinguishes
  installed-wheel STDIO on a disposable local Git repository, development
  serialization under the locked SDK, and SDK negotiation against a synthetic
  peer. Windows and macOS wheel runs, named-client behavior, remote
  transports, and alternate SDK pins are outside this qualification.

## Claim tiers

- **Stable prep**: The historical `GADISP` preparation is complete and `v1.4.0`
  was published on 2026-07-19. Publication is not fleet acceptance. The v13
  hardening record is `docs/status/V13_EXECUTION.md`. Current work is indexed in
  `docs/status/V14_EXECUTION.md`.
- **Beta**: Multi-repo support, STDIO, and secondary tool readiness remain beta
  surfaces. Passing TOOLRDY evidence is readiness evidence, not a GA support
  claim or a support-matrix expansion.
- **GA**: GA claims require a separate hardening roadmap with enforced release
  governance, current end-to-end production evidence, and explicit support-tier
  acceptance for every advertised language/runtime surface.

Product-level release posture continues to use the shared GABASE labels
`public-alpha`, `beta`, `GA`, `experimental`, `unsupported`, and
`disabled-by-default`. The row-level support tiers below use the frozen
GASUPPORT labels `GA-supported`, `beta`, `experimental`, `unsupported`, and
`disabled-by-default`.

## Machine-checkable support facts

`PluginFactory.get_plugin_availability()` and `list_plugins` are the canonical
machine-readable support-fact surfaces. Each `plugin_availability` row exposes:

- `state` for default availability in the current sandbox posture.
- `sandbox_supported` for whether a hardened sandbox module exists.
- `specific_plugin` and `availability_basis` for specialized-plugin versus
  registry-only behavior.
- `activation_mode` for default, extra-required, or disabled-by-default paths.
- `plugin_module`, `required_extras`, `remediation`, and `error_type` for
  exact module and optional-dependency posture.

These fields are support evidence, not marketing copy. Secondary-tool readiness
evidence in `docs/validation/secondary-tool-readiness-evidence.md` remains
readiness evidence only and must not be used as proof of broader language,
topology, or install-surface support expansion.

## Language and runtime support

| Language | Support tier | Runtime behavior | Parser status | Sandbox support | Required extras | Symbol quality | Semantic support | Known limitations |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Bash | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| C | GA-supported | Specialized plugin | Specific parser | Default sandbox module | Core | High for C symbols | Optional provider/API key | Header ownership and macro semantics are best effort |
| C# | beta | Specialized plugin | Specific parser | Default sandbox module | Core | Medium to high | Optional provider/API key | Sandbox map includes `c_sharp`/`csharp`; project references are best effort |
| C++ | GA-supported | Specialized plugin | Specific parser | Default sandbox module | Core | High for common C++ symbols | Optional provider/API key | Template and macro expansion remain best effort |
| CMake | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| CSS | GA-supported | Specialized HTML/CSS plugin | Specific parser | Default sandbox module | Core | Medium selectors/rules | Optional provider/API key | CSS and HTML share one plugin implementation |
| CSV | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Low document-like rows | Optional provider/API key | Treated as text/data, not code symbols |
| Dart | beta | Specialized plugin | Specific parser | Default sandbox module | Core | Medium to high | Optional provider/API key | Flutter semantics are best effort |
| Dockerfile | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic instructions | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Elixir | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Elm | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Erlang | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Fortran | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Go | beta | Specialized plugin | Specific parser | Default sandbox module | Core | Medium to high | Optional provider/API key | `go doc` lookups need a local `go` command |
| GraphQL | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic schema/query symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Haskell | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| HTML | GA-supported | Specialized HTML/CSS plugin | Specific parser | Default sandbox module | Core | Medium elements/ids/classes | Optional provider/API key | HTML and CSS share one plugin implementation |
| Java | beta | Specialized plugin | Specific parser | Default sandbox module | `java` extra required (`uv sync --locked --extra java`, with every other extra in use) | Medium to high | Optional provider/API key | Without the extra (`javalang`) the plugin reports `missing_extra` and does not load, and a build names the files it leaves out |
| JavaScript | GA-supported | Specialized plugin | Specific parser | Default sandbox module | Core | High for common JS/JSX patterns | Optional provider/API key | Framework-specific semantics are best effort |
| JSON | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Low document/data symbols | Optional provider/API key | Treated as structured data, not executable code |
| Julia | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Kotlin | beta | Specialized plugin | Specific parser | Default sandbox module | Core | Basic to medium | Optional provider/API key | `Plugin` export is normalized; language semantics remain best effort |
| LaTeX | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Low document sections | Optional provider/API key | Document-oriented extraction only |
| Lua | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Makefile | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic targets | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Markdown | beta | Specialized document plugin | Specific parser | Default sandbox module | Core | Headings and document chunks | Optional provider/API key | Not a programming-language symbol index |
| MATLAB | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Objective-C | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| OCaml | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Perl | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| PHP | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Plain Text | disabled-by-default | Simple text plugin | Text scanner | Reported as `unsupported` in default sandbox mode | Core | Text chunks only | Optional provider/API key | Default ignore patterns exclude `.env*`, `*.key`, `*.pem`, `*.p12` and `*.log` files |
| Python | GA-supported | Specialized plugin | Tree-sitter plus Jedi | Default sandbox module | Core | High for Python symbols | Optional provider/API key | Dynamic runtime behavior is best effort |
| R | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Regular Expression | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Low pattern chunks | Optional provider/API key | Treated as text/pattern data |
| reStructuredText | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Low document sections | Optional provider/API key | Document-oriented extraction only |
| Ruby | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| Rust | beta | Specialized plugin | Specific parser | Default sandbox module | Core | Basic to medium | Optional provider/API key | `Plugin` export is normalized; language semantics remain best effort |
| Scala | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| SCSS | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic selector/rule symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| SQL | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic query/table references | Optional provider/API key | Dialect semantics are best effort |
| Swift | beta | Specialized plugin | Specific parser | Default sandbox module | Core | Medium to high | Optional provider/API key | Platform SDK semantics are best effort |
| TOML | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Low key/value chunks | Optional provider/API key | Treated as structured data |
| TypeScript | GA-supported | Specialized plugin | Specific parser | Default sandbox module | Core | High for TS/TSX patterns | Optional provider/API key | `.ts` and `.tsx` files, whatever `tsconfig.json` leaves out; its path mappings are not used |
| Vim Script | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Basic structural symbols | Optional provider/API key | Available only when sandbox is explicitly disabled |
| XML | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Low element chunks | Optional provider/API key | Treated as structured data |
| YAML | disabled-by-default | Generic Tree-sitter registry path | Registry grammar | Reported as `unsupported` in default sandbox mode | Core | Low key/value chunks | Optional provider/API key | Treated as structured data |

## Install and tool surfaces

| Surface | Support tier | Default posture | Evidence basis | Notes |
| --- | --- | --- | --- | --- |
| STDIO query tools (`search_code`, `symbol_lookup`, `get_status`, `list_plugins`) | beta | Primary LLM surface | `stdio_runner._build_tool_list()`, readiness-gated tool descriptions, `plugin_availability` facts | Indexed query results are authoritative only when readiness is `ready`; `search_code` also supports additive `source_type="friction"` / `source_type="history"` filters, `friction_categories`, `history_labels`, `history_repos`, and `include_source_metadata` |
| STDIO mutation and summarization tools (`reindex`, `write_summaries`, `summarize_sample`) | beta | Secondary tool surfaces behind readiness gates | `tool_handlers.py`, TOOLRDY evidence, readiness-refusal tests | Non-ready repos fail closed, except that a `reindex` of the whole repository runs in the states a rebuild repairs; the artifact is readiness evidence, not support expansion |
| STDIO session tool (`handshake`) | beta | Needed before the other tools only when `MCP_CLIENT_SECRET` is set | `stdio_runner._build_tool_list()`, `mcp_server/cli/handshake.py` | Guards the local STDIO session only |
| Python client (`mcp_server.client`, `IndexItClient`) | beta | Supported local programmatic API | `mcp_server/client.py`, `mcp_server/client_types.py`, PYCLIENT tests/docs | Local-only API for `search_code`, `symbol_lookup`, `reindex`, and `get_status`; it shares readiness-aware search behavior with MCP `search_code` and returns typed `index_unavailable` results, except that searches and lookups serve the published generation, labelled `stale_commit`, while a live rebuild indexes a newer commit |
| FastAPI admin and diagnostics surface | beta | Secondary/admin surface | `README.md`, `docs/GETTING_STARTED.md`, `docs/MCP_CONFIGURATION.md` | Do not treat FastAPI as the primary LLM interface |
| Native source install via `uv sync --locked` | beta | Canonical local development and operator path | `pyproject.toml`, `uv.lock`, install docs | This is the preferred local install path while the release remains pre-GA |
| Python distribution name on PyPI (`index-it-mcp`) | beta | Canonical distribution name; `1.6.0` is the latest release published on PyPI | package naming note, install docs, `docs/status/public-package-identity.md`, delivered acceptance in `docs/operations/v13-release.md` | Install `pip install index-it-mcp==1.6.0`: it requires `mcp>=2.2,<2.4`, co-installs with PMCP 3.x, and its delivered acceptance installed the PyPI wheel with no lock constraints. `1.5.1` (caps `mcp<2`) stays installable. `1.2.0` through `1.5.0` are yanked (unbounded `mcp`). Source install and locally built wheels remain supported development paths |
| Docker image `ghcr.io/consiliency/code-index-mcp@sha256:...` | beta | Published container path; the release asset `image-reference.txt` names the digest. The tags `:v1.4.0` and `:latest` are not updated and point to an older release | Docker guide, release evidence, image naming tests | Container docs must keep the same topology and readiness limits as native docs |
| Semantic search (`uv sync --locked --extra semantic` plus provider config) | experimental | Optional extra and provider-dependent | extras docs, config env vars, support-fact notes; INFERGATE rollout gate (`docs/status/INFERENCE_ROLLOUT.md`) | Requires semantic readiness `ready` for the active profile; ready `semantic: true` responses expose semantic source/profile/collection metadata, while `enrichment_unavailable`, `summaries_missing`, `vectors_missing`, `vector_dimension_mismatch`, `profile_mismatch`, or `semantic_stale` return explicit semantic refusal or failure instead of lexical fallback. Retrieval-rollout gate verdict is `dark_opt_in` (gate not yet passed — dense/hybrid arms `not_run` for lack of live provider evidence), so this remains experimental, not default-enabled. A live provider run's numbers count only after the queried collection's resident `collection-provenance.v1` binding verifies against the frozen corpus (matching `indexed_commit`/`corpus_sha256`, recorded profile/provider revision, matching `point_set_id`); an unverified collection is out of contract |
| Reranking (`uv sync --locked --extra rerank` plus provider/model config) | experimental | Optional extra and provider-dependent | extras docs and support-fact notes; INFERGATE rollout gate (`docs/status/INFERENCE_ROLLOUT.md`) | Treat as opt-in ranking improvement, not baseline query behavior. Learned reranking stays OPT-IN / not default-enabled: the predeclared rollout gate has NOT passed (`hybrid_rerank` verdict `dark_opt_in` — insufficient provider evidence; holdout not used for tuning). A default flip requires a live run whose queried collection's resident `collection-provenance.v1` binding verifies against the frozen corpus before `hybrid_rerank` metrics are counted |
| Default sandboxed plugin execution | beta | Default security posture | `sandbox_supported`, `activation_mode`, sandbox docs | Coverage varies by language and is authoritative through `plugin_availability` |
| Unsandboxed or sandbox-disabled plugin path | disabled-by-default | Explicit operator opt-in only | `activation_mode=disabled_by_default`, sandbox docs | Enabling unsandboxed fallback does not widen documented default support |
| Same-repo sibling worktrees and non-default indexed routing | unsupported | Outside the indexed-routing contract | readiness classifier, v3 topology docs, failure-matrix tests | Use native search or readiness remediation instead of treating this as indexed support |

## Parser stack and grammar cache

The parser stack is treesitter-chunker 8.x, tree-sitter 0.26.x and
tree-sitter-language-pack 1.20.0 (Consiliency/Code-Index-MCP#115). Verified
prewarm in chunker 8.0.0 requires that exact language-pack release. Support
tiers above are unchanged by the upgrade.

- **Grammar delivery.** Language-pack 1.20 no longer bundles parser libraries.
  It downloads them on first use into a versioned cache,
  `<root>/tree-sitter-language-pack/v1.20.0/libs` (about 93 MB for the 47
  registry grammars). The root is `TREE_SITTER_LANGUAGE_PACK_CACHE_DIR`, else
  `$XDG_CACHE_HOME`, else `$HOME/.cache`, else the running user's passwd home
  `.cache`. Run `mcp-index grammars prefetch` while
  network access is available. It first caches the platform parser bundle
  after checking it against the release manifest, size and SHA-256 pinned in
  treesitter-chunker 8, then extracts every registry grammar from that bundle,
  and fails if the bundle cannot be verified. Neither the cache folder nor a
  folder above it may be group- or world-writable (mode 775 or 777); sticky
  folders above it, such as `/tmp`, are fine. `mcp-index grammars check` verifies
  every grammar loads offline. A cold cache with no network fails with
  `DownloadError`/`LanguageNotFoundError`. A warm cache works offline and
  read-only. The pack refuses a cache directory that is not owned by the
  running user or is group- or other-writable, so the cache is per user. For
  shared installs, `mcp-index grammars prefetch --export-libs DIR` copies the
  libraries to a world-readable directory that any user loads through
  `TREE_SITTER_LANGUAGE_PACK_LIBS_DIR=DIR`. The pack loads that directory
  first, without an ownership check, into the server and every sandbox worker,
  so it must be owned by root or the service user and must not be group- or
  other-writable; `mcp-index grammars check` fails otherwise, and also when a
  library in it is writable by others or is a symlink. The export writes each
  library to a temporary file and renames it into place, so re-exporting on a
  live host does not disturb running processes. It refuses symlinked path
  components, an existing directory that is writable by others (such as
  `/tmp`) or holds anything but parser libraries, and only sets mode 0755 on
  directories it creates. Container images do this into
  `/opt/tree-sitter-language-pack/libs`, CI prefetches before the agent gate,
  and sandboxed plugin workers keep the host cache root and libs directory
  (resolved to absolute paths against the host's working directory) even
  though their environment is scrubbed.
- **Sandboxed workers never download grammars.** The pack downloads from
  native code that the worker's Python socket guard cannot see, so a
  network-denied worker (the default) also loads grammars from the local cache
  only. It points `TREE_SITTER_LANGUAGE_PACK_MANIFEST_URL` at an unknown-scheme
  sentinel that fails before any socket is created, and it refuses, with
  `DownloadError`, any grammar that is not already extracted in the cache or
  present in the libs directory, as well as the pack's download, prefetch and
  manifest entry points. A cold, missing or rolled-over cache (for example
  after a 1.20.x patch release moves the versioned directory) therefore fails
  the plugin load closed, with no connection and nothing written to the host
  cache, instead of downloading. A warm cache loads read-only. Prefetch on the
  host after every pack upgrade. A plugin that calls the pack's native module or
  public loader classes directly, or changes its own environment (for example
  clearing the manifest URL), is outside this cooperative guard: it can create
  the versioned cache directory and a lock file, and with the manifest URL
  cleared it can download. This matches the sandbox's cooperative model; the
  guard does not contain malicious plugins.
- **Missing grammars degrade per language.** A file whose plugin needs a
  grammar that is not loadable offline (not in the cache or libs directory) is
  never stored without chunks. "Language" is the registry language of the
  file's extension, and `typescript` needs the `typescript`, `tsx` and
  `javascript` grammars, because its plugin loads all three. `html` and `css`
  each need both the `html` and the `css` grammar. Document-plugin
  languages (`markdown`, `plaintext`) never load a grammar and are not
  affected (Consiliency/Code-Index-MCP#117).
  - *Staged full and incremental builds* (sync, the ref poller, `reindex` of a
    whole repository) decide availability once when the build starts. A
    grammar that becomes unavailable partway through a build (for example a
    language-pack upgrade clearing the cache) is handled the same way as one
    missing at the start, also when every grammar loaded when the build
    began. They leave every language with a missing grammar out of the
    generation whole:
    its files are not indexed, and any of its rows the previous generation
    held (files, symbols, chunks, FTS rows, vectors) are removed, so a stale
    or chunkless row never appears as authoritative and a full walk and an
    incremental update store the same rows. The other languages publish
    normally. If every admitted file is left out, the build refuses to publish
    with code `grammar_unavailable` and the previous generation, or
    `missing_index`, stays in place. Retained history or document rows do not
    count as indexed source for this check.
  - *Readiness stays `ready`.* Repository readiness gains an additive
    `coverage` object: `{"state": "complete"}`, or `{"state": "degraded",
    "unavailable_languages": [...], "missing_grammars": [...],
    "deferred_files": n, "recoverable": bool, "remediation": "..."}`
    (`coverage` is `null` when no index could be inspected). The
    `get_status` repository rows carry `coverage` and `coverage_status`, and
    the `grammars` block lists `repositories_degraded`. While coverage is
    degraded, `search_code` returns its envelope (`results`, `coverage`,
    `note`) instead of the bare result list, and every `symbol_lookup`
    response carries `coverage` and `note`, whether or not the symbol was found.
    The left-out languages have no rows, so they never appear in results.
  - *Repair.* Once the missing grammars load (for example after
    `mcp-index grammars prefetch` or `--export-libs`, no restart needed), the
    next sync, or the ref poller's next tick with an unchanged branch tip,
    indexes only the left-out languages' files through an incremental build
    with an empty change set. Rows, chunk ids and vectors of the other
    languages are untouched, and the chunk identity scheme does not change. An
    explicit whole-repository `reindex` also restores full coverage. A repair that
    fails is not retried on every poll: the ref poller waits longer each time, up
    to 30 minutes, and then rebuilds the whole index.
  - *Artifacts.* A degraded generation is never uploaded or turned into a
    commit artifact. Restore refuses an artifact that carries the marker, and
    one that lacks any committed file this host would index (an uploader older
    than this change drops the marker but archives the partial rows), so the
    caller builds locally instead.
  - *Watcher sweep.* Files of a left-out language are not drift, so they never
    force a full rebuild; the repair above indexes them.
  - *Other index paths stay fail-closed.* Path-scoped (subdirectory or
    single-file) `reindex` through the MCP tool or the gateway, the watcher
    and the stdio background index fail such files with
    `grammar_unavailable`, as before.
  - *Missing extras.* Java files without the `java` extra are handled like files
    of a missing grammar (Consiliency/Code-Index-MCP#233): a build leaves them
    out, names some of them and counts all. `coverage` then also has
    `missing_extras` (`["javalang"]`). The next sync or poll after the extra is
    installed indexes them, without a new commit.
  - *Prefetched hosts.* With every grammar loadable and the `java` extra
    installed no language is left out. An unsafe libs directory whose grammars all
    load is complete coverage too; `get_status` reports it as `libs_dir_unsafe`.
  - `get_status` reports a `grammars` block with `state` (`ready`,
    `grammar_unavailable`, or `libs_dir_unsafe`), the missing grammars, the
    affected language codes, libs-directory problems and the remediation, and
    the server logs an error at startup when grammars are missing.
- **One file that cannot be parsed does not block the index**
  (Consiliency/Code-Index-MCP#208). Markdown with about 2,000 nested `>`
  characters is one example. Every staged build (sync, the ref poller, `reindex`)
  publishes such a file as plain text: text search finds its current content, but
  it has no chunks or vectors, and no symbols except, in Markdown, its title and
  headings. Nothing of its earlier content is kept.
  - *Notice.* `coverage` is `degraded` and also has `incomplete_file_count` and
    `incomplete_files` (`file`, `language` and `reason`, the name of the error).
    The answers and `get_status` rows carry it as described above, empty answers
    too. `get_status` and `mcp-index repository status` name up to 100 files, an
    answer up to 5; the count is exact. Files outside `MCP_ALLOWED_ROOTS` are
    counted but not named. HTTP `/search`, `/symbol` and `/graph/search` say the
    same in the `X-Index-Coverage` header, also for a missing grammar. A scoped
    `reindex` and `mcp-index repository sync` name such files too.
  - *Limit.* A plugin may fail on at most 5 files, counted over the whole index
    and not per update; with more, the build fails as before, and the readiness
    advice says why. As after any failed build, the previous index then serves only
    while it matches the current commit; if it is degraded, its answers still say
    so. A few odd files, such as a parser's own test data, stay below the limit;
    more suggest a broken plugin. HTML and CSS share one plugin. The first build of
    an index also fails if a plugin fails on all of its files and has more than one.
    Later builds do not ask that, so deleting the last good file does not block the
    index. A new clone of such a repository is a first build again: change or
    exclude the files there.
  - *Listed but not counted.* A file is also listed if only its chunks could not
    be made, or if the C# plugin fell back to simple patterns. Such a file never
    failed a build, whatever the error was, and still does not.
  - *What still fails the build.* If the plugin itself gives up on a file, only an
    error about the content is tolerated: a recursion limit, or an unexpected
    value or structure. Timeouts, a lost worker, memory, disk, storage and import
    errors, any error raised from one of these, and errors of an unknown kind then
    fail the build.
  - *Trying again.* The file is parsed again when it changes, on a full rebuild,
    and once by the next sync or poll after the version of this package, Python,
    `treesitter-chunker`, `tree-sitter`, `tree-sitter-language-pack` or `javalang`
    changes. A source checkout edited without a new version is not noticed; run
    `mcp-index repository sync --force-full`. Once every file parses, coverage is
    `complete` again.
  - *Artifacts.* An index with such a file is degraded, so it is not uploaded.
    Change the file, or exclude it with `.mcp-index-ignore`.
  - *Not noticed.* Some plugins skip a part of a file they do not understand
    without an error; coverage stays `complete` then.
- **Grammar names.** The public language code `c_sharp` is unchanged; the pack
  grammar is `csharp`.
- **Platform floor.** The language-pack Linux wheels need glibc 2.34 or newer.
- **Index identity.** The scheme follows the chunker major: treesitter-chunker
  8.x indexes are stamped `treesitter_chunk_id_v8`. An index built with 7.x
  (`treesitter_chunk_id_v7`), 6.x (`treesitter_chunk_id_v6`) or 4.x
  (`treesitter_chunk_id_v4`) reports `scheme_mismatch`, fails closed and needs
  a full `reindex`; it is never mixed with 8.x ids. The 8.x chunk-id algorithm
  is unchanged from 6.x and 7.x for the text
  the indexer passes it, so the rebuild is required by the scheme guard, not by
  changed ids. For that reason it keeps the summaries of unchanged files from a
  6.x or 7.x index if the semantic profile, summary endpoint and model are the
  same. Semantic profiles fingerprint the full chunker version, so
  older vectors read as profile-incompatible until rebuilt.
- **Python.** Source installs and wheels built from `main` require Python 3.14
  (`requires-python = ">=3.14"`). The required agent gate runs on Python 3.14
  only, in hosted Linux CI; that is CI evidence, not installed-runtime
  acceptance. Published `1.6.0` and earlier declare `>=3.12` and are unchanged.

## Summarization runtime (BAML)

Summarization prompts contain the indexed repository's source code. A
configured profile endpoint is called first, directly through its
OpenAI-compatible API. The Cerebras route after it uses the generated `baml_sdk`
and the `baml-bridge` 0.28.0 runtime. A single chunk can then also go directly
to Cerebras, Anthropic or OpenAI, or to the client through MCP sampling, where
the deployment settings permit it. The rest of this part, up to the call
timeouts, is about the BAML calls only.

**Run recording and Boundary upload are off by default.** baml-bridge 0.21+
records every call in `$BAML_HOME/btel`. Without `BAML_HOME` that is `.baml/btel`
next to the `baml.toml` of the project it runs in, for example a source checkout,
or `~/.baml/btel` outside a project. When `BOUNDARY_API_KEY` is set or a saved
`baml auth login` exists, it uploads the recordings to Boundary's cloud
(`api.prod.bcs.boundaryml.com`).
`scripts/generate_baml_sdk.py` bakes `off` into the generated SDK as its own
default, so the default holds no matter which code imports `baml_sdk` first.

| `MCP_BAML_TELEMETRY` | Effect |
|---|---|
| unset, blank or whitespace (for example compose's `${MCP_BAML_TELEMETRY:-}`) | off |
| `off`, `false`, `0`, or any unrecognized value | off |
| `true` | keeps the default, which is off |
| `low`, `medium` or `high` | records at that level (opt-in) |

- Only `MCP_BAML_TELEMETRY` is honored. Upstream's `BAML_TELEMETRY` variable is
  ignored by this SDK, so `BAML_TELEMETRY=off` neither disables nor enables
  anything.
- The level is read once, when `baml_sdk` is first imported. Restart the
  process to change it.
- Opting in uploads recordings, which include prompts containing source code,
  to Boundary whenever `BOUNDARY_API_KEY` or a saved Boundary login is present.
  To keep them local, set `BOUNDARY_API_KEY=local`. Omitting HTTP bodies
  (`[bridge] http_bodies = false` in `baml.toml`, then regenerating) does not
  keep source code out: at `medium` and `high` the recordings still hold the
  function's inputs.

**LLM call timeouts.** Each BAML summary call has a 5 minute total timeout
and a 10 second connect timeout. A call to a profile endpoint has three times
`timeout_s`, at least 10 seconds. Summarization also gives each file one budget
for its whole pass (three times `call_timeout_s` when configured or three times
`timeout_s` otherwise, with a 15-second minimum). The single-file
`summarize_file_chunks` path uses that budget by default, or an explicit timeout
when supplied. The model probe, the batch and the fallback share the file's
budget, which is capped by any caller deadline.

**SDK API.** In 0.28.0, await `SummarizeFileChunks` and `SummarizeChunkAlone`
directly. Synchronous calls use the `_sync` suffix, including spec helpers such
as `SummarizeFileChunks_spec_sync` and `requested_model_sync()`. The latter
returns the bare model name (`gpt-oss-120b`). The default `schema_attempts = 1`
means BAML does not ask the provider again to repair a malformed response.

### C2 summary decisions (local enforce, offline validation only)

`MCP_SUMMARY_DECISIONS` defaults to `off`. Unknown values disable decisions.

**Enforce is local.** The `enforce` mode uses verified syntax templates and
eligible predecessors directly. It never contacts Typesafe AI, reads
`TYPESAFE_API_KEY` or needs the commercial opt-in for these checks. It adds no
permission for anything else. Generation for unresolved targets and the
configured profile's model probe, which reuse requires, keep their existing
gates. A file window or lazy entry which ordinary generation would refuse
returns no local result either. When a lazy entry is left to generation, a
direct API prompt can include the verified file, cut to a size limit. Each
window still covers at most four groups, of four targets then singletons. One
target without verified evidence sends its whole group to ordinary generation.
Turning the mode off applies from the next group.

**Shadow sends source.** It is observational only and requires an explicitly
selected `MCP_DEPLOYMENT_PROFILE=commercial`, `MCP_ALLOW_COMMERCIAL_EGRESS=1`,
permission for both commercial egress and learned models, the approved
`typesafeai` decision provider and a configured `TYPESAFE_API_KEY`. An eligible
request can send the whole verified Python file, symbol spans and previous chunk
text to Typesafe AI. Allow up to four requests per selected file window, in
groups of four real targets followed by singletons. Each request is limited to
64 KiB of encoded state and at most two seconds within the available window.
Shadow leaves generation unchanged, even with an injected offline fixture. A
mixed generation batch may still include the whole file and save no calls.

- A verified field getter or setter, explicit re-export, literal constant or
  generated identity wrapper can yield a preview-only `local_descriptions`
  entry. The entry never supplies a stored summary, an embedding or strict
  coverage. Search warmup continues to drain metadata-bearing entries without
  live inference or storage. The separate lazy writer remains non-authoritative.
- Reuse needs a unique authoritative profile generation with a verified model
  and matching prompt fingerprint. A versioned audit digest binds the output
  to the indexed source and Python syntax. Even a changed sibling body or
  directive invalidates the whole file. Single-file replacement can carry up
  to 16 predecessor rows and 64 KiB in memory for that operation. Missing or
  ambiguous evidence, unsupported code and staged rebuilds use normal
  generation. No historical source or vectors are restored.
- `summarize_sample` with `persist=false` never writes, including during
  recovery. Its legacy `summaries_written` counts returned generated summaries
  in previews. For actual writes use the per-file
  `summary_work.summaries_committed`. Local descriptions are excluded from
  both counts. Missing IDs and drain status describe authoritative coverage.
- `summary_work` separates decision attempts (Jev requests, always zero in
  `enforce`), requested targets, generation calls (including failed attempts
  and recovery), accepted generations, local descriptions, committed reuse
  and fallback reasons. Calls count provider invocations above SDK-internal
  retries. For successful `write_summaries`,
  `chunks_summarized` counts committed rows. Zero work keeps the legacy
  synchronous `persisted=true` and task `persisted=false` distinction.

### C1 role search (offline validation only)

Python `ClientSearchOptions(query="make_widget", role="calls")` and STDIO
`search_code` accept `defines`, `calls`, `tests` or `config`. Select
`RERANKER_TYPE=role-decision` explicitly on the enhanced dispatcher.
`MCP_ROLE_DECISIONS` defaults to `off`. Missing roles and disabled or unknown
modes keep ordinary search ordering. Simple, semantic, fuzzy, history and
friction searches, and any other reranker, keep their existing retrieval and
report `unsupported_role` on successful role requests.

**Shadow can send code.** The `shadow` mode sends the query, requested role,
relative paths, selected snippets and spans to TypeSafe AI Jev only with
`MCP_DEPLOYMENT_PROFILE=commercial`, `MCP_ALLOW_COMMERCIAL_EGRESS=1`,
both commercial and learned-model permissions, the approved `typesafeai`
provider and a configured credential. It returns the original results in
their original order. No live threshold is calibrated. In `enforce` mode
only injected offline fixtures can authorize a Jev permutation. No live
accuracy, cost or latency claim follows from these tests.

Role ranking retains the baseline top K. A symbol query can fill spare
slots with BM25 matches for the identifier. A full K cannot gain new hits.
Only the first eight candidates are scored, four at a time followed by
singletons. A failed batch discards all decision scores. When learned
models are permitted, enforce can fall back to local TF-IDF using an
already installed scikit-learn. It downloads nothing. An unavailable local
scorer, lexical-only or unknown profile, cancellation or exhausted budget
keeps the baseline. `MCP_RERANK_TIMEOUT_S` covers all batches and fallback
together, with a shorter cap when needed to finish the STDIO request.
At most two role workers run at once per process. Waiting for a slot
uses the same budget. A timed-out worker retains its slot through cleanup.

The optional `rerank` diagnostics report provider, `attempted_count`
(Jev requests), fallback provider, reason in `error`, and whether the order
changed. They contain no decision evidence or probabilities. HTTP and
cross-repository ranking are unchanged.

## V13 Verification Boundary

Published tiers above are unchanged. The `>=3.14` package requirement (from
`main`; published `1.6.0` and earlier declare `>=3.12`) and OS-independent
classifier are compatibility declarations, not proof of every Python release or
operating system. The historical V13 installed-runtime evidence is Linux and
Python 3.12; Python 3.14 needs its own installed-runtime acceptance (wheel,
container and PMCP pilot) before the next release, and macOS and Windows need
their own installed-runtime evidence before rollout on those combinations. No blanket 48-language result
is implied by a Python fixture or a registry inventory.

The installed wheel smoke now checks fresh and upgraded SQLite databases,
registered Git indexing, real SDK queries/refusals and a second STDIO session.
The container smoke exercises the configured non-root HTTP startup and mounted
Git fixture, not only health. A failing node blocks distribution acceptance;
actual results belong in `docs/validation/v13/DIST.json`, not this description.
BAML generation and runtime are pinned together at 0.28.0; regeneration is
offline and does not call the inference client declared in the source contract.
BAML run recording (local `BAML_HOME` files and Boundary upload) is off by
default on every path; see "Summarization runtime (BAML)" for the opt-in.
V13 has historical accepted DIST, STATE, SAFETY, DATA and PILOT receipts bound
to their recorded source commits, not to subsequent PREP repairs. The historical
PILOT proves its independently installed candidate through PMCP 2.7.3, MCP
Inspector 2.6.0 and the HTTP admin UI on Linux/Python 3.12.12, including bounded
local inference and query/index contention. See `docs/validation/v13/PILOT.json`
and `docs/operations/v13-pmcp-pilot.md` for exact source/artifact identities.
The 1.4.1 candidate was accepted, published and delivered-accepted as recorded in
`docs/status/V13_EXECUTION.md`. 1.5.0 is published with partial delivered
acceptance; its corrective release 1.5.1 is published and its delivered wheel
and image acceptance passed, as recorded in `docs/operations/v13-release.md`.
1.6.0 is published with partial delivered acceptance (PMCP rehearsal and browser
not run). 1.2.0 through 1.5.0 are yanked. Historical PILOT acceptance is not
proof for 1.5.0, 1.5.1 or 1.6.0. This does not establish fleet readiness, general retrieval quality, immutable
provider-build identity, or support on untested platforms. PREP code review and
SHIP publication remain required for each candidate; the published 1.4.0 package
predates v13. Existing support tiers and opt-in retrieval gates are unchanged.

## Notes

- Optional semantic and reranking behavior depends on extras, provider
  configuration, and API keys or local model endpoints. It should not be
  treated as unconditional support. Lexical readiness alone is not enough for
  semantic query support.
- `list_plugins` is the canonical detailed capability surface. Each
  `plugin_availability` row includes `language`, `state`, `sandbox_supported`,
  `specific_plugin`, `plugin_module`, `availability_basis`,
  `activation_mode`, `required_extras`, `remediation`, and `error_type`.
- Registry-only languages remain bounded by the default sandbox posture. If a
  language is reported as `unsupported` with `activation_mode` set to
  `disabled_by_default`, that is evidence for the row above, not permission to
  advertise the language as default-on support.
- TOOLRDY evidence in
  `docs/validation/secondary-tool-readiness-evidence.md` remains readiness
  evidence only. It can justify readiness wording for existing secondary tools
  but must not be used as proof of broader support expansion.

<!-- V14 CLAIMS START -->
The [2026-12-03 interim compatibility evaluation](status/MCP_COMPATIBILITY_EVALUATION.md#interim-compatibility-evaluation-2026-12-03)
records the tested client, runtime and platform scopes. Final integration
remains open and rollout remains controlled.
<!-- V14 CLAIMS END -->
