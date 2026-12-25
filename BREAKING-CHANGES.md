# Breaking Changes

This file logs every schema bump and other breaking changes to Code-Index-MCP.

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
4. Run `mcp-index repository sync` in each repository. With semantic search on,
   it embeds every file again; with `SEMANTIC_SEARCH_ENABLED=false` it rebuilds
   only the text index, and `mcp-index repository sync --force-full` with
   semantic search on makes the vectors later.
5. Start the servers again, and publish index archives again.

A server or watch that runs the new version does the same rebuild by itself, at
the next commit or as soon as a file is saved or added. Run the sync before you
start it if you want to choose the time. Going back to an older chunker needs
another full rebuild and also deletes the summaries.

The rebuild also repairs symbol names in files with non-ASCII characters. A kept
summary of such a file can still have been written with the wrong name in its
request. It is written again when the file changes.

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

## P10 (2026-04-18): `strict_compatibility` default flipped to True

`IndexManager.select_best_index` now raises `SchemaMismatchError` by default
when the on-disk index schema version does not match the expected current version.

**Migration**: Re-index affected repositories with
`mcp-index repository sync --force-full`. The `--rebuild-on-schema-mismatch`
flag of `mcp-index stdio` / `serve` is still accepted but has no effect.

## Schema migration history

| Migration | Date | Summary |
|---|---|---|
| 001_initial_schema | 2025-01-28 | Initial SQLite schema (files, symbols, chunks tables) |
| 002_relative_paths | 2025-03-28 | Relative-path migration |
| 003_stable_ids | 2025-01-28 | Stable symbol IDs |
| 004_semantic_points | 2025-03-12 | Semantic/embedding point storage |
| 005_chunk_summaries | 2025-03-16 | Chunk summaries table |
