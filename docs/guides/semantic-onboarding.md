# Semantic Onboarding

Semantic search readiness is stricter than ordinary indexed search readiness.
A repository can be lexically ready for `search_code` and `symbol_lookup` while
still being semantically not ready. Semantic readiness is fail-closed and is
reported separately from lexical readiness.

Semantic readiness requires all of the following durable local evidence for the
active semantic profile:

- `code_chunks` exist for the indexed repository.
- `chunk_summaries` exist for those chunks.
- `semantic_points` link those chunks to vectors for the active profile.
- the stored vector metadata matches the current profile fingerprint, vector
  dimension, and collection identity.

When any of those checks fail, semantic readiness reports a specific not-ready
state such as `summaries_missing`, `vectors_missing`,
`vector_dimension_mismatch`, `profile_mismatch`, or `semantic_stale`. Lexical
readiness does not imply semantic readiness.

### Updating an index built with older embedding text

The `source-evidence-v2` recipe uses the file path, declarations, chunk
metadata and source. It drops descriptions inferred solely from a specific
module name. The recipe participates in the semantic profile fingerprint.
An old vector generation can therefore report `semantic_stale` even with
the same model and dimensions. Keep serving ready lexical queries and
schedule a full semantic rebuild with the configured profile before
relying on semantic results. Check semantic readiness again after publication.
Preserve old generations and any imported document vectors until their
owners and retention requirements have been checked. If retained vectors
have an incompatible profile, the build may refuse to copy them. Recreate
them from the original inputs under the current profile before retrying.
Do not relabel old vectors by editing their metadata.

The installed STDIO summary tools report whether the runtime has a writer
or whether a configured writer lacks an available sampling or provider path.
A runtime without a writer cannot start one by changing provider settings.
Use the supported summary workflow below for the registered generation.

This guide shows how to set up semantic search for Code-Index-MCP with:

- local Qdrant (auto-started via Docker)
- a profile-selected enrichment endpoint for chunk summaries
- a profile-selected embedding endpoint for vectorization

## Quick Start

```bash
mcp-index setup semantic
```

The command performs preflight checks and, by default, starts local Qdrant if it is not reachable.
Starting Qdrant needs Docker, `QDRANT_API_KEY` set, and the file
`docker-compose.qdrant.yml` in the current folder, as in a source checkout, or
named by `QDRANT_COMPOSE_FILE`.
Without the key nothing is started. Set `QDRANT_URL` as well, or index builds
do not use this server.

If the chat endpoint, the embedding dimension or the collection does not match
the active profile, the command names the blocker. The HTTP gateway
(`mcp-index serve`) then turns semantic search off, and updates written directly
to the current index write no vectors. Staged builds, such as
`mcp-index repository sync`, do not use this result: they check the embedding
endpoint and their own collection.
When the only blocker is `collection_missing`, the non-dry-run setup path
reports a `collection bootstrap` outcome and creates the active profile
collection before re-running semantic preflight. Staged builds do not store
their vectors in that collection: each index generation gets its own.

## Where Settings Live

Semantic profiles come from the first of these that is set:

1. `SEMANTIC_PROFILES_JSON`. The profile file is then not read, and the
   endpoint and model variables below do not change these profiles.
2. `code-index-mcp.profiles.yaml`: the file named by `MCP_PROFILES_PATH`, else
   the one in the current folder, else the one in the source checkout.
   `SEMANTIC_ENRICHMENT_BASE_URL` and `SEMANTIC_EMBEDDING_BASE_URL`, or the older
   `VLLM_*` variables, replace its addresses. An empty variable counts as unset.
3. A built-in Voyage profile, `legacy-default`.

`SEMANTIC_DEFAULT_PROFILE` selects the profile by its ID. Unset or empty, it means
`oss_high`, or the built-in profile if there is no profile file. The value
`legacy-default` selects the first profile of the file, which in the bundled one is
the Voyage profile `commercial_high`. An ID that no profile has is refused.

Variables can also be set in `.env.local`, `.env` or `.env.native` in the root of
the Code-Index-MCP checkout; a variable that is already set wins. A `.env` in an
indexed repository is not read. `setup semantic --qdrant-url` works only while
`QDRANT_URL` is unset, and `--openai-api-base` only for a profile that has no
embedding address of its own.

> **Tip**: Keep profile-local endpoints in `code-index-mcp.profiles.yaml`. Global
> `OPENAI_API_BASE` remains only a fallback for older flows and should not be the
> primary way to steer `oss_high`.

### Write Your Own Profile

Copy `code-index-mcp.profiles.yaml` and set `MCP_PROFILES_PATH` to the copy. These
rules hold for a profile file:

- A profile with its own server needs `provider: openai_compatible` and the address
  in `serving.vllm.base_url`. An address under `serving.ollama` is not used.
- `summarization.base_url` is the address for summaries, and
  `summarization.api_key_env` names the variable with its key (`OPENAI_API_KEY` if
  you name none).
- `SEMANTIC_ENRICHMENT_BASE_URL` replaces the summary address of every profile in the
  file that has settings under `summarization`, but not the name of its key. Unset it
  when you change from your own server to a hosted one.
- An address that is there but blank is refused, for example `base_url: "${MY_SERVER}"`
  with that variable unset.
- Quote a profile ID that is a number, `yes` or `no`. Without quotes, `no` becomes
  `False` and `1.50` becomes `1.5`. Two profiles with the same ID are refused.

In `SEMANTIC_PROFILES_JSON`, addresses and the names of the key variables are in
`build_metadata`. Name an address and its key in the same pair:

| Use | Address | Variable with the key |
|---|---|---|
| Embeddings | `openai_api_base` | `openai_api_key_env` |
| Embeddings, if `openai_api_base` is missing | `embedding_api_base` | `embedding_api_key_env` |
| Summaries | `enrichment_api_base` | `enrichment_api_key_env` |

An embedding address whose key is named only in the other pair is refused. So is a
summary address in `summarization.base_url`, unless `enrichment_api_base` has the same
one.

A profile without an embedding address uses `OPENAI_API_BASE`, or else
`http://localhost:8001/v1`. A JSON profile also tries `OPENAI_BASE_URL` before that
last address, but refuses it if the profile names a key other than `OPENAI_API_KEY`.

### Switch Summaries or a Profile Off

| Setting in the profile | Effect |
|---|---|
| `enabled: false` beside other settings under `summarization` | No code goes to a summary model. Stored summaries and vectors are kept, so a complete index stays searchable |
| `summarization: false` | No code goes to a summary model. In a profile file this also removes a summary address named there, and semantic search is then unavailable until `mcp-index repository sync --force-full` has embedded every file again; stored summaries are reused |
| `enabled: false` on the profile itself | Nothing goes to its summary or embedding model, and semantic search is unavailable. The next index update drops its vectors and keeps the summaries of unchanged code |

If only summaries should stop, prefer the first form for a profile that has settings
under `summarization`:

```yaml
summarization:
  enabled: false
  # leave the other settings as they are
```

- Semantic search needs a summary of every chunk. Once new or changed code is indexed
  with summaries off, it is unavailable for the whole repository until you switch them
  on again. Text search goes on.
- After you switch a profile on again, the next `mcp-index repository sync` embeds all
  files.
- A value that is neither true nor false counts as off. `enabled:` with nothing after it
  counts as missing, so it stays on.
- A profile without a `summarization` section, or with plain `summarization: true`,
  names no summary address, and `SEMANTIC_ENRICHMENT_BASE_URL` does not apply to it. Its
  summaries go to a hosted provider if its key is set and the deployment profile allows
  it. To stop that, name your endpoint or switch summaries off. In a profile file, plain
  `summarization: false` keeps the existing vectors of such a profile.
  `summarization: {enabled: false}` gives it a summary address, so an existing index has
  no semantic search until you run `mcp-index repository sync --force-full`.
- An empty profile in a profile file (`p: {}`) gets no summaries from a hosted provider,
  but its embeddings still go to Voyage.

## Key Environment Variables

- `SEMANTIC_SEARCH_ENABLED=true`
- `SEMANTIC_AUTOSTART_QDRANT=true`  # only for `mcp-index serve`; for `setup semantic` use `--no-autostart-qdrant`
- `SEMANTIC_STRICT_MODE=false`  # with `true`, `repository sync` and `artifact sync` exit 1 if semantic work does not finish, although the text is published
- `SEMANTIC_PREFLIGHT_TIMEOUT_SECONDS=10`
- `SEMANTIC_STAGE_TIMEOUT_SECONDS=`  # time limit for one build's semantic stage; default 120, see "Large First Semantic Build"
- `QDRANT_URL=http://localhost:6333`  # no default for staged builds: without it they store vectors as files in the index folder
- `QDRANT_API_KEY=`  # required for server-mode Qdrant; must match the server's `QDRANT__SERVICE__API_KEY` (see `docs/operations/qdrant-authentication.md`)
- `QDRANT_COMPOSE_FILE=docker-compose.qdrant.yml`
- `SEMANTIC_ENRICHMENT_BASE_URL=http://ai:8002/v1`
- `SEMANTIC_ENRICHMENT_MODEL=chat`
- `SEMANTIC_EMBEDDING_BASE_URL=http://ai:8001/v1`
- `VLLM_SUMMARIZATION_BASE_URL=http://ai:8002/v1`  # compatibility shim only
- `VLLM_EMBEDDING_BASE_URL=http://ai:8001/v1`  # compatibility shim only
- `OPENAI_API_BASE=http://localhost:8001/v1`  # legacy fallback only
- `OPENAI_API_KEY=`  # not needed for your own server on a private address; elsewhere a placeholder such as `vllm-local` is refused
- `VOYAGE_API_KEY`

## CLI Examples

```bash
# Validate only
mcp-index setup semantic --dry-run

# Strict mode
mcp-index setup semantic --strict

# JSON output for CI
mcp-index setup semantic --json

# Select profile
mcp-index setup semantic --profile commercial_high
```

## Verify Services

```bash
curl -H "api-key: $QDRANT_API_KEY" http://localhost:6333/collections
curl http://ai:8002/v1/models   # oss_high enrichment proxy
curl http://ai:8001/v1/models   # oss_high embedding endpoint
```

## What Preflight Proves

`setup semantic` and `mcp-index index check-semantic` now perform a semantic
preflight for the active profile that stays read-only with respect to summaries
and vectors:

- an enrichment chat smoke sends a redacted OpenAI-compatible chat request to
  the selected enrichment endpoint using the configured chat model
- an embedding smoke verifies the returned vector dimension matches the active
  profile; for a Voyage profile only the key is checked
- a Qdrant collection check verifies collection existence, namespace identity,
  vector dimension, and distance metric without creating or mutating the
  collection
- API-key reporting remains metadata-only: env-var name plus presence boolean,
  never the secret value
- when any check fails, the command emits a structured blocker, semantic vector
  writes remain fail-closed until remediation is complete, and the phase stays
  read-only with respect to summaries and vectors
- for `oss_high`, the preflight also distinguishes the configured enrichment
  model identifier from the effective served model actually used for the chat
  smoke; this is how a configured `chat` alias can resolve to a concrete local
  Gemma model without hiding the operator-facing contract
- `setup semantic` also reports a `collection bootstrap` state. Typical values
  are `dry_run`, `created`, `reused`, or `blocked`.

## Default `oss_high` Layout

- This profile comes from `code-index-mcp.profiles.yaml`, which an installed
  package does not include. Without a profile file, the only profile is
  `legacy-default` (Voyage `voyage-code-3`, 1024 dimensions). It has no summary
  endpoint, so the preflight cannot report it as ready.
- Enrichment uses `${SEMANTIC_ENRICHMENT_BASE_URL:http://ai:8002/v1}` with
  `${SEMANTIC_ENRICHMENT_MODEL:chat}`.
- Embeddings use `${SEMANTIC_EMBEDDING_BASE_URL:http://ai:8001/v1}` with
  `Qwen/Qwen3-Embedding-8B`.
- Legacy `VLLM_SUMMARIZATION_BASE_URL` and `VLLM_EMBEDDING_BASE_URL` remain
  accepted as compatibility shims when the newer `SEMANTIC_*` vars are unset.
- `uv sync --locked` installs the default OpenAI-compatible client stack; no extra
  semantic install is required just to reach the local enrichment or embedding
  endpoints.
- When the enrichment endpoint does not literally serve `chat` but advertises a
  single compatible local model, semantic preflight reports both the configured
  model and the effective served model it used.

## Readiness Notes

- `get_status` exposes lexical readiness separately from semantic readiness.
- `uv run mcp-index repository status` is the operator-facing status surface:
  it now prints lexical readiness, semantic readiness, and active-profile
  preflight separately, plus the active profile, active collection, collection
  bootstrap state, and durable semantic evidence counts for summaries, vectors,
  and collection linkage.
- `search_code(semantic=true)` refuses with semantic readiness metadata when
  summaries, vectors, or profile compatibility are missing.
- For a semantically ready registered repository, `search_code(semantic=true)`
  stays on the semantic path end to end. Ready responses expose
  `semantic_source`, `semantic_profile_id`, and `semantic_collection_name`.
- Semantic runtime failures are explicit: `semantic=true` returns
  `code="semantic_search_failed"` with `semantic_fallback_status=failed_runtime`
  instead of silently degrading to lexical or plugin results. If the cause is a
  refused redirect or a missing key, `details` names the setting to change.
- Explicit lexical queries keep the existing lexical response shape.
- Semantic search remains experimental and provider-aware; do not treat a
  lexically ready repository as semantically query-ready unless the semantic
  readiness surface reports `ready`.
- `docs/status/SEMANTIC_DOGFOOD_REBUILD.md` records past rebuilds of this
  project's own repository, up to 2026-04-30. It says nothing about your index.
  Use `mcp-index repository status` for that.

## Full Reindex Pipeline

In semantic mode, a full `reindex` now runs the build in a fixed order:

1. lexical/chunk persistence
2. authoritative summary generation for the targeted chunks/files
3. semantic vector writes

The semantic vector stage is strict. If authoritative summaries are missing for
targeted chunks, or if semantic preflight says the active profile cannot write
vectors, semantic vector writes are skipped and semantic readiness stays
not-ready even when lexical indexing completed successfully.

`reindex` reports the semantic stage additively. Operators should expect to see
whether summaries were written, whether semantic vectors were written, and
whether the semantic stage was blocked before any vector write or failed after
lexical persistence.

The bounded semantic-stage vocabulary includes:

- `blocked_missing_summaries`
- `blocked_summary_plateau`
- `blocked_summary_timeout`
- `blocked_summary_call_timeout`
- `blocked_summary_generation`
- `blocked_summary_ownership`
- `blocked_preflight`
- `blocked_semantic_batch`
- `blocked_semantic_batch_timeout`
- `blocked_storage_error`
- `failed_semantic_batch`

If a live force-full rerun still hangs without surfacing one of those stages,
the remaining blocker is below the semantic-stage accounting layer.

Below-semantic lexical/storage blockers are reported separately. After
`mcp-index repository sync --force-full`, read them in the file
`force_full_exit_trace.json` in the index folder:

- `lexical_stage`
- `last_progress_path`
- `in_flight_path`
- `storage_diagnostics`, when the lower path blocks: the result of
  `SQLiteStore.health_check()`, with `journal_mode`, `busy_timeout_ms`,
  `wal_checkpoint` and the SQLite/WAL/SHM file sizes

`mcp-index repository status` prints the paths and part of the diagnostics under
"Force-full exit trace".

Manual summary tools stay separate from the full-sync contract:

- `write_summaries` is an explicit summary-only operation. It can populate
  authoritative summaries, but it does not claim semantic vector success.
- `summarize_sample` is a diagnostic/sample tool for inspecting summary output
  and does not satisfy the full-sync semantic build contract by itself.

If the profile switches summaries off, none of these ways is tried. Otherwise, when a
chunk is summarized on its own, the configured profile endpoint is tried
first, with the surrounding file as context. If it gives no summary and
`CEREBRAS_API_KEY` is set, BAML tries Cerebras next. One direct provider follows:
the first of Cerebras, Anthropic and OpenAI that has a key. A failure there does
not move on to the next provider. MCP client sampling is the last fallback. The
deployment profile must permit commercial egress for all of these fallbacks.

The same permission covers the profile endpoint itself. If the profile names a
known hosted API, such as the OpenAI endpoint in the bundled `commercial_high`
profile, any `MCP_DEPLOYMENT_PROFILE` other than `commercial` with
`MCP_ALLOW_COMMERCIAL_EGRESS=1` refuses it before the model probe, the semantic
preflight chat check and each summary request. Private and local hosts still
require permission to use learned models.
Selecting `lexical_only` stops both the enrichment model probe and the chat
check. Leaving the variable unset keeps the earlier unrestricted behavior.
The check cannot detect unlisted providers or private forwarding proxies.
The embedding endpoint follows the same rule for documents and queries.

A summary or embedding endpoint gets source text without a key only if it is
assumed to be your own: a loopback, private or Tailscale address, a name without
a dot such as `ai`, a private suffix such as `.internal` or `.svc`, or any
unlisted host when `MCP_DEPLOYMENT_PROFILE` is `fleet_local` or
`standalone_local`. Anywhere else, a missing, blank or placeholder key (such as
`vllm-local` or `your-key`) refuses the request, and the message names the
variable to set. If your own server checks no key, any value that is not a
placeholder works. If your own server is refused, its summary requests are not
passed to another provider. Semantic preflight reports the same refusal.

An endpoint gets only the key that its profile names. `OPENAI_API_KEY` is used if the
profile names it or names none. If the variable that the profile names is empty, your
own server is called without a real key and a hosted API is refused.

After a connection failure, that endpoint is skipped for the rest of the file
call, or of the single-chunk call when a chunk is summarized on its own. This
applies to every route that would reach it, including BAML and the direct
provider. A rate limit skips only the affected model and credential. If a batch
times out or returns a server error, recovery tries a smaller single-chunk
request before skipping the endpoint. If a profile batch returns no usable
summaries, recovery can add one request per selected chunk within the remaining
limits. A partly successful batch keeps its valid results without retrying the
missing entries. Recovery skips earlier successful batches.

BAML resolves the Cerebras key when it sends a request. To match a rate limit
to the key actually used during rotation, each call copies `CEREBRAS_API_KEY`
to a temporary `MCP_BAML_KEY_*` environment variable. The client references
that name so opt-in recordings omit the key value. The variable is removed
when the call ends. Child processes started during the call can inherit it.
Use an explicit environment allowlist when launching child processes that
must not receive provider keys.

Two time limits apply to the model probe (`GET /models`). If the file call's own
deadline passes while the probe is running, or every probe slot is busy, the
attempt stops without a summary request. If only the probe's socket times out, or
the response is an error or not a model list, the model is unverified: the
request uses the configured model name, and its summary is not reused later as
verified evidence.

## Large First Semantic Build

A full semantic build summarizes every chunk before it writes any vector, and it
does that inside a staged generation. If it reaches a limit or the endpoint
fails, the build still publishes its text and the summaries written so far. Text
search works, and semantic search reports that it is not ready and why. The next
`mcp-index repository sync` for that repository, or the next commit, continues
with the missing summaries and vectors. A running server also tries again by
itself, after 5 minutes, then 15 minutes, 1, 4 and 12 hours later, and stops
after the fifth try. A restart starts the count again, and each running server
counts for itself. It does not try again if a process ended during the semantic
work, or if the summary passes ran out (`SEMANTIC_SUMMARY_PASS_BUDGET`).
`repository sync --all` only reports the gap. If a repeated sync makes no
progress, the published index stays in use unchanged. If the process is stopped,
the staged generation is discarded with every summary written in it.

Three limits can stop a build. The warning names the one that was reached:

| Limit | Default | Setting that raises it |
|---|---|---|
| Summary passes in one build of more than one file (one file, or one Markdown chunk, per pass) | 8 | `SEMANTIC_SUMMARY_PASS_BUDGET` (`0` removes the limit) |
| Time for one summary call (one pass over a file, with its model check, requests and fallbacks) | 180 seconds for the bundled `oss_high` profile, otherwise 30 seconds | `timeout_s` under the profile's `summarization` section in `code-index-mcp.profiles.yaml`. The limit is three times that value and at least 15 seconds |
| Time for the whole semantic stage: summaries, embedding and vector writes | 120 seconds | `SEMANTIC_STAGE_TIMEOUT_SECONDS` |

To change `timeout_s`, copy `code-index-mcp.profiles.yaml` from the
Code-Index-MCP repository, edit the copy and set `MCP_PROFILES_PATH` to it. An
installed package does not include this file. If you had no profile file, do this
before step 2 below and select a profile with `SEMANTIC_DEFAULT_PROFILE`: the
profiles in the file name their own models and endpoints, and summaries made
without them are not reused. Profiles defined with
`SEMANTIC_PROFILES_JSON` cannot set it and use the 30-second limit.

Existing vectors are not always kept. If an update to a new commit cannot reach
the embedding provider or the vector store when it starts, or if its process is
killed during the semantic work, the next repair embeds the whole repository
again. So does a repair that finds some stored vectors missing from the vector
store. That costs as many embedding calls as a full rebuild. That also happens
if the whole collection is gone, or if the embedding model or its settings
changed and a new commit was indexed since. It does not happen if the process
was killed before the semantic work began, or while it built an already indexed
commit again: the next commit with a few changed files then embeds only what is
new or missing. In that last case, an automatic full build, for example after a
force-push, an automatic repair of the same commit, or a plain sync that has to
rebuild everything publishes only the text, and the commit after it embeds the
whole repository. `mcp-index repository sync --force-full` and a `reindex` of the
whole repository embed everything at once.

If the embedding model or its settings changed and there is no new commit, run
`mcp-index repository sync --force-full`.

Finishing a large repository with repeated syncs can take many of them.
`mcp-index repository summarize` fills in the summaries first and keeps its work
even when it is stopped. It writes
authoritative chunk summaries straight into the repository's ready, published
index, in bounded windows, so each window keeps what it wrote:

```bash
mcp-index repository summarize REPO [--limit N] [--max-seconds S] [--json]
```

- `REPO` is a repository ID, name or registered path.
- `--limit N` stops after `N` chunk summaries; `--max-seconds S` stops
  starting new summary calls after `S` seconds of summarizing. `0` (the
  default) leaves that dimension unbounded. A summary call already in flight
  when the window closes finishes and is kept.
- Progress lines report summaries written, chunks remaining and elapsed time.
  `written` counts summaries actually stored (the drop in chunks still
  missing a current summary), not what the provider returned. `--json`
  prints a final JSON summary on stdout (progress goes to stderr): `status`
  (`complete`, `partial`, `interrupted`, `stalled` or `aborted`),
  `stop_reason`, `written`, `remaining_at_start`, `remaining`,
  `elapsed_seconds`, plus the `profile_id`, `prompt_fingerprint` and
  generation it wrote under.
- A rerun continues with only the chunks still missing a current summary.
- Each provider batch (one file's chunks in a call) is stored in one
  transaction, so a batch is either stored whole or not at all.
- Ctrl-C (or SIGTERM) stops after the current summary call; what was stored
  stays stored. Stops are checked between provider calls: a call already in
  flight, including the provider SDK's own short retries, finishes first, and
  no further call (fallback step, batch or model probe) starts after it. A second Ctrl-C abandons the call in flight, including a batch
  that is being stored, without keeping any of that batch.
- Exit codes: `0` complete or partial, `1` refused, stalled (a whole pass
  stored nothing: an unreachable endpoint, or output with only unknown chunk
  IDs) or aborted (during the window the repository was unregistered or
  re-registered, or its published generation or commit changed; checked after
  every pass, before any success is reported), `130` interrupted.

Summaries are built only from the published index: chunk text comes from
the index and the surrounding file context from the published commit (read
with `git cat-file blob`, as the staged build reads its inputs), never from
the working tree. Editing, committing or switching branches during a window
therefore cannot leak into a stored summary. A later commit only makes the
summaries of files whose content changed stale; the next staged rebuild drops
those and keeps the rest.

It writes the same rows a staged build writes: `is_authoritative=1`, the
active profile ID, and the prompt fingerprint derived from that profile's
summarization endpoint and model. The next staged rebuild keeps those rows
(`prepare_generation` retains summaries whose profile, fingerprint and file
content still match) and skips summarizing them. Changing the profile's
summarization endpoint or model changes the fingerprint, which makes the
prefilled summaries stale.

The command refuses, with exit code `1`, a described reason and nothing
written, when:

- the repository is not registered (`repository_not_registered`);
- its lexical readiness is not `ready`, for example `stale_commit`
  (`repository_not_ready`): sync it first;
- no semantic profile or summarization endpoint is configured
  (`summarization_unconfigured`);
- the profile is switched off, cannot be used, or switches summaries off
  (`summarization_disabled`);
- another writer holds the repository writer lock (`writer_lock_held`);
- a staged rebuild is running or left a publication marker
  (`staged_rebuild_in_progress`). It never writes to a staged generation.

The command holds the repository writer lock for the whole window, so a sync
or watcher update for that repository waits (and may time out and retry
later) until the window ends. Keep windows bounded with `--max-seconds`.

Procedure for a large first build (for example `oss_high` with self-hosted
inference):

1. Register the repository if needed (`mcp-index repository register PATH`).
   From inside it, bring it to lexical `ready` with a text-only sync, then check
   `mcp-index repository status`:

   ```bash
   SEMANTIC_SEARCH_ENABLED=false mcp-index repository sync
   ```

   This step is recommended, not required. With semantic search enabled, this
   first sync would itself be a full semantic build. It could stop at the limits
   above, but would still publish its text.
2. Export the same semantic settings the final build will use
   (`SEMANTIC_DEFAULT_PROFILE`, the summarization endpoint and model). For
   self-hosted inference, also export `MCP_DEPLOYMENT_PROFILE=fleet_local`.
   Without it, a failed summary can fall back to a commercial provider whose
   key is set.
3. Prefill in windows until nothing remains, for example two-hour windows:

   ```bash
   mcp-index repository summarize REPO --max-seconds 7200 --json
   ```

   Repeat (or schedule) the command until it reports `"remaining": 0`. Each
   window resumes where the last one stopped. Commits between windows are
   fine: repeat the text-only sync from step 1 before the next window, and only
   chunks of changed files need new summaries.
4. Run the build with semantic search enabled and enough time to embed every
   chunk, for example four hours:

   ```bash
   SEMANTIC_SEARCH_ENABLED=true SEMANTIC_STAGE_TIMEOUT_SECONDS=14400 \
     mcp-index repository sync --force-full
   ```

   It reuses the prefilled summaries and only embeds. The longer limit applies
   to this command only. A later update that has to rebuild every vector needs
   it too.
5. Confirm `Semantic readiness: ready`:

   ```bash
   SEMANTIC_SEARCH_ENABLED=true mcp-index repository status
   ```

If step 4 reaches a limit, text search keeps working and the prefilled summaries
are kept. Raise the limit named in the warning and continue from step 3.

`SEMANTIC_SUMMARY_PASS_BUDGET=0` is the alternative when one uninterrupted
build is acceptable. Raise `SEMANTIC_STAGE_TIMEOUT_SECONDS` with it, because the
summaries then count against the same time limit. The prefill is the resumable
option.

### Embed Again After a Chunker Change

A new version of the chunker makes the stored vectors incompatible, and
semantic search stays off until the repository is embedded again. If
`mcp-index repository status` reports `scheme_mismatch`, text search is refused
too until the index is rebuilt.

- **An index from chunker 6 or 7** (1.5.0 and later) that moves to chunker 8, and
  any index without `scheme_mismatch`, keeps the summaries of unchanged files. A
  summary counts only for the endpoint and model it was written with, so export
  the settings of step 2 first. Then start with step 4. To have text search back
  sooner, run `SEMANTIC_SEARCH_ENABLED=false mcp-index repository sync
  --force-full` before it, with the same settings exported.
- **After any other `scheme_mismatch`** no old summary can be reused, so this is a
  first build again. Run `SEMANTIC_SEARCH_ENABLED=false mcp-index repository sync
  --force-full`, then continue with step 2 of the procedure above.

### Retire Old Qdrant Collections

On a Qdrant server, each index generation that writes vectors gets its own
collection. Removing an old generation does not remove its collection. These
commands do that. They use `QDRANT_URL` and `QDRANT_API_KEY`:

```bash
mcp-index repository collections list
mcp-index repository collections delete NAME [NAME ...]        # shows the plan only
mcp-index repository collections delete NAME [NAME ...] --yes  # deletes
```

`list` changes nothing. It shows the point count and vector size of each
collection, and one of these states:

| State | Meaning | Can be deleted |
|---|---|---|
| `keep` | An index generation on this machine refers to it (live, pinned with `<id>.keep`, or still on disk), a quarantined copy of an index does, or a semantic profile names it | No |
| `candidate` | It was created on this machine under a repository registration that still exists, and its generation was removed | Yes |
| `unknown` | This machine cannot tell who uses it | Only with `--include-unknown` |

`unknown` does not mean unused. The server may be shared, and this machine sees
only its own indexes. Check the other machines and projects first. Collections
of generations built or removed before this command existed, such as all those
of 1.6.0, are `unknown` too and always need `--include-unknown`.
So are those of a repository that was unregistered, and those named like an old
plugin's collections (`code-embeddings-<language>`), because any machine or
project may have written them.

After a full rebuild the old collection stays on `keep` for a while:

1. The previous generation is kept for a rollback. With the default
   `MCP_INDEX_GENERATION_RETENTION=2` it is removed at the second indexed commit
   after the rebuild, or later if a running process still has it open. A
   generation that is pinned, or that retention has no record of, stays until
   you remove it.
2. If the rebuild replaced an index of an older chunker or schema, a copy of that
   index stays in a `quarantine` folder. It is never removed automatically, and
   it keeps the collection. `list` shows its full path. If you will not go back
   to that index, move the copy and any `-wal` and `-shm` file beside it
   elsewhere, or delete them. The same applies to an earlier index file outside
   the `generations` folder.

Then run `list` again. The index also keeps a list of replaced vectors that are
still to be deleted. That list does not keep a collection. Once the server shows
that the collection is gone, `delete` removes its entries from the live index.

The proof for a `candidate` is a mark that a build leaves next to its vectors:
a hash of the machine ID (`/etc/machine-id`) and the registration of the
repository. A checkout copied to another machine therefore proves nothing
there, even if the registry was copied too. Where there is no machine ID, as on
macOS and in many containers, retired collections stay `unknown`. Two cases
cannot be told apart, so check the other machine before you delete a
`candidate`:

- a cloned disk or a container image that keeps its machine ID, if the registry
  was cloned too
- a copy of this index, with its registry, that still searches a collection
  after this machine has retired it

- Names must be exact. Patterns are not accepted, and one refused name stops the
  whole command before anything is deleted.
- Nothing is deleted while a registry or index on this machine cannot be read.
  The message says which one. Name further registries with `--registry PATH`.
- Before each deletion the command checks again that the collection is not in use
  and has the same number of points. It stops at the first failure.
- Afterwards it reads the server again and reports each name as deleted, still
  there or not attempted. The exit code is `0` only if all of them are gone.
- Deleted vectors cannot be restored, only built again. Keep the output of
  `list` from before the deletion.

## Incremental Mutation Contract

Incremental mutation follows the same ordered semantic contract as full sync:

1. lexical/chunk persistence
2. authoritative summary generation or summary reuse when the stored semantic
   fingerprint still matches
3. strict semantic vector writes

Changed chunks invalidate stale semantic evidence before re-embedding. That
includes authoritative summaries when chunk content or the summary contract
changes, plus vector linkages for stale chunk, subchunk, and file-summary
entries.

Deletes remove both authoritative summaries and semantic vectors for the
affected file. Renames may preserve authoritative chunk summaries only when the
stored profile and prompt fingerprints still match, but the file-summary vector
is rotated through the same summary-first rebuild path so path-sensitive
semantic context does not go stale.

Watcher-triggered repair uses the same summary-first mutation contract as
direct incremental sync. This phase is limited to mutation durability and
watcher repair; it does not change semantic query routing and does not claim
dogfood rebuild evidence.

## Troubleshooting

- Qdrant unreachable
  - set `QDRANT_API_KEY`, then run `docker compose -f docker-compose.qdrant.yml up -d qdrant`
  - ensure port `6333` is free
- OpenAI-compatible endpoint unreachable
  - check the selected profile's enrichment or embedding host/port
  - verify `SEMANTIC_ENRICHMENT_BASE_URL` and `SEMANTIC_EMBEDDING_BASE_URL`
- Wrong chat model or blocked semantic writes
  - verify `SEMANTIC_ENRICHMENT_MODEL` matches a model served by the enrichment endpoint
  - rerun `setup semantic --json` to inspect the structured blocker and remediation
  - if the configured `chat` alias resolves to a concrete served model, confirm
    the report shows both the configured model and the effective model
- Collection bootstrap succeeded but summaries are still zero
  - run `uv run mcp-index repository status` and confirm active-profile preflight is `ready`
  - run `mcp-index repository summarize REPO --limit 5`: it stores a few summaries
    or names the cause
  - if that works but `repository sync --force-full` still ends with
    `summaries_missing`, the build reached a limit or the endpoint failed. The
    warning says which; see "Large First Semantic Build"
- Repository status stays `stale_commit` after a long force-full rebuild
  - compare `Current commit` and `Indexed commit` in `uv run mcp-index repository status`
  - if the indexed commit did not change, the build itself failed: a build that
    only misses semantic work still publishes its text. Read `Last sync error` in
    the same output
  - if `search_code(semantic=true)` returns `index_unavailable` with
    `safe_fallback: "native_search"`, the indexed query surface is still
    blocked before semantic-path acceptance can be re-checked
  - if the bounded semantic-stage strings above never appear, read
    `lexical_stage`, `last_progress_path`, `in_flight_path` and
    `storage_diagnostics` in `force_full_exit_trace.json` before assuming the
    semantic stage is at fault
- Voyage provider failing
  - verify `VOYAGE_API_KEY`
- Preflight output
  - `setup semantic --json` reports resolved enrichment and embedding endpoints separately
  - preflight reports collection validation, vector dimension checks, whether it can write semantic vectors, and the collection bootstrap outcome
  - API-key reporting is metadata-only: env-var name plus presence boolean, never the secret value
