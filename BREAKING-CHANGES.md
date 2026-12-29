# Breaking Changes

This file logs schema bumps and the main breaking changes. `CHANGELOG.md` has
the others, with their upgrade steps.

## Unreleased: Python 3.14 is required

`index-it-mcp` 1.6.0 and older run on Python 3.12 and newer.

**Migration**: Install Python 3.14 and create the virtual environment again
before you upgrade.

## Unreleased: the gateway requires the current index schema

At startup the gateway accepts only an index with the current schema, 7. It
refuses an older one instead of upgrading it. `INDEX_SCHEMA_VERSION`, if set,
still decides; `CHANGELOG.md` says when to keep it.

**Migration**: Register the repository and run
`mcp-index repository sync --force-full`.

## Unreleased: refresh tokens are sent in the request body

`POST /api/v1/auth/refresh` and `POST /api/v1/auth/logout` of the HTTP gateway
take `{"refresh_token": "..."}` as JSON. A `refresh_token` in the URL gets a 400
with the code `refresh_token_in_url`. A body with any other field gets a 422.

**Migration**: Move the token from the query to a JSON body. Logging out without
a refresh token works as before.

## Unreleased: `MCP_ALLOWED_ROOTS` also limits answers and the Python client

With `MCP_ALLOWED_ROOTS` set, symbol, graph and STDIO search answers leave out
files outside the roots, as `/search` over HTTP already did. `search_code` and
`symbol_lookup` of the Python client did not read the variable before; now a
repository outside it gives empty answers. Nothing changes when it is unset.

**Migration**: Add every folder whose files clients should see to
`MCP_ALLOWED_ROOTS`, also in the environment of programs that use the Python
client. See `docs/security/path-guard.md` for what stays unlimited.

## Unreleased: semantic profiles are read more strictly

An embedding endpoint gets only the key that its profile names. A profile with a
blank address, or with its own server but no `provider`, is refused instead of using
a hosted provider. `enabled: false`, on a profile or under its `summarization`, now
takes effect. An empty address variable counts as unset.

**Migration**: Run `mcp-index setup semantic --dry-run`; it names a setting that has to
change. Some profiles need `mcp-index repository sync --force-full` afterwards:
`CHANGELOG.md` says which. See
`docs/guides/semantic-onboarding.md` for the rules.

## Unreleased: Compose files publish fewer ports and need a Grafana password

The files under `docker/compose` publish most ports on `127.0.0.1` only. Both
production files do not start without `GRAFANA_ADMIN_PASSWORD`.

**Migration**: Set `GRAFANA_ADMIN_PASSWORD`. To reach a port from another machine, see
"Ports and Passwords" in `docker/README.md`.

## Unreleased — BAML 0.28.0 Python bindings

Direct imports from `baml_sdk` now require `baml-bridge==0.28.0`. Replace
`await SummarizeFileChunks_async(...)` with `await SummarizeFileChunks(...)`
and make the same change for `SummarizeChunkAlone`. Synchronous callers must
use the `_sync` suffix on functions and spec methods, for example
`SummarizeChunkAlone_spec_sync(...).build_request_sync()`.

## Unreleased: chunk ids move to `treesitter_chunk_id_v8`

**Every index must be rebuilt once; until then search refuses it. All vectors
are made again, and published index archives must be published again.**

treesitter-chunker 8 moves the chunk-identity scheme with its major. Indexes
built with chunker 7.x (`treesitter_chunk_id_v7`) or older report
`scheme_mismatch`; semantic profiles read as profile-incompatible, and index
archives built with an older chunker are refused. The chunk ids themselves are
unchanged for the text the indexer passes, so the rebuild is required by the
scheme guard. It keeps summaries written with chunker 6 or 7 if their file, the
semantic profile and the summary endpoint and model are unchanged.

`mcp-index grammars prefetch` now verifies and caches the pinned parser bundle
before extracting grammars, and fails when it cannot. It refuses a cache folder
if that folder or any folder above it is group- or world-writable (mode 775 or
777); sticky folders above it, such as `/tmp`, are fine.

**Migration**:

1. Stop every server and watch of the old version, also the ones that editors
   started. One that keeps running rebuilds the index in its own format at the
   next change, and that deletes the summaries.
2. Run `mcp-index grammars prefetch`. On a computer without network, run
   `mcp-index grammars check` first: if it reports `0 missing`, skip the
   prefetch. It fails there if only the parser libraries were copied.
3. If you use semantic search, export the same profile, summary endpoint and
   summary model as before, also for a text-only run. Otherwise the saved
   summaries are dropped, with a warning that says how many and why, and must be
   paid for again.
4. Commit or discard edits to tracked files, then run
   `mcp-index repository sync` in each repository. With semantic search on,
   it embeds every file again; with `SEMANTIC_SEARCH_ENABLED=false` it rebuilds
   only the text index, and `mcp-index repository sync --force-full` with
   semantic search on makes the vectors later.
5. Start the servers again, and publish index archives again.

A server or watch that runs the new version does the same rebuild by itself, at
the next commit or as soon as a file is saved or added, but only while tracked
files have no uncommitted edits. Run the sync before you start it if you want to
choose the time. Going back to an older chunker needs
another full rebuild and also deletes the summaries.

The rebuild also repairs symbol names in files with non-ASCII characters. A kept
summary of such a file can still have been written with the wrong name in its
request. It is written again when the file changes.

## 1.6.0 (2026-11-09): `mcp` 2.x is required

The requirement is `mcp>=2.2,<2.4`; 1.5.1 required `mcp>=1.27,<2`.

**Migration**: Remove any `mcp<2` pin. Code in the same environment that
imports the `mcp` SDK must use its 2.x API.

## 1.5.0 (2026-11-08): chunk ids move to `treesitter_chunk_id_v6`

treesitter-chunker 6 (Code-Index-MCP#115) changes chunk identity. Indexes built
with chunker 4.x report `scheme_mismatch` and fail closed; semantic profiles
read as profile-incompatible. Grammars are no longer bundled with
tree-sitter-language-pack 1.20, and the Linux wheels need glibc 2.34 or newer.

**Migration**: Run `mcp-index grammars prefetch` (again after every
language-pack upgrade), then a full `reindex`, then rebuild semantic summaries
and vectors. Without a prefetch, files that need a grammar fail with
`grammar_unavailable` and the generation is not published.

## 1.5.0 (2026-11-08): baml-bridge 0.23.0 and the generated BAML SDK

`baml-bridge` moves from 0.20.1 to 0.23.0 (Code-Index-MCP#119) and `baml_sdk/`
is regenerated. Generated `FunctionSpec.client_id()` is now
`requested_model()` and returns the bare model name. Call recording is
controlled only by `MCP_BAML_TELEMETRY` (off by default); upstream
`BAML_TELEMETRY` is ignored.

**Migration**: Replace `client_id()` calls with `requested_model()`. Move any
`BAML_TELEMETRY` setting to `MCP_BAML_TELEMETRY`, noting that `low`, `medium`
or `high` uploads prompts containing source code when a Boundary key or saved
login exists.

## 1.4.0 (2026-07-19): chunk ids move to `treesitter_chunk_id_v4`

Indexes built with chunker 3.x or older report `scheme_mismatch` and fail closed.

**Migration**: Rebuild the index in full.

## P10 (2026-04-18): `strict_compatibility` default flipped to True

`IndexManager.select_best_index` now raises `SchemaMismatchError` by default
when the on-disk index schema version does not match the expected current version.
The gateway does not raise: with `STRICT_INDEX_COMPATIBILITY` at its default,
`true`, it logs the mismatch at startup and does not use such an index.

**Migration**: Re-index affected repositories with
`mcp-index repository sync --force-full`. The `--rebuild-on-schema-mismatch`
flag of `mcp-index stdio` / `serve` is still accepted but has no effect.

## Schema migration history

| Migration | Date | Summary |
|---|---|---|
| 001_initial_schema | 2025-05-29 | Initial SQLite schema (repositories, files, symbols and search tables) |
| 002_relative_paths | 2025-06-11 | Relative paths and content hashes |
| 003_stable_ids | 2025-12-27 | Code chunks table with stable chunk ids |
| 004_semantic_points | 2026-03-03 | Semantic/embedding point storage |
| 005_chunk_summaries | 2026-03-12 | Chunk summaries table |
| 006_chunk_summary_audit_metadata | 2026-07-06 | Audit columns for chunk summaries |
| 007_schema_reconciliation | 2026-10-12 | Completes schemas left by partial upgrades from versions 2 to 6 |
