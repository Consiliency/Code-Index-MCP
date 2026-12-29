# CLI Setup Reference

## Command Group

`mcp-index setup`, or `python scripts/cli/mcp_cli.py setup` in a checkout

## Semantic Setup

`python scripts/cli/mcp_cli.py setup semantic`

### Options

- `--autostart-qdrant/--no-autostart-qdrant` (default: enabled)
- `--strict/--no-strict` (default: `SEMANTIC_STRICT_MODE`, `false`)
- `--qdrant-url <url>` (must end in its port; ignored when `QDRANT_URL` is set)
- `--openai-api-base <url>` (used only by a profile without its own embedding
  address; for `oss_high` set `SEMANTIC_EMBEDDING_BASE_URL`)
- `--profile <profile_id>` (default: `SEMANTIC_DEFAULT_PROFILE`, `oss_high`). A
  profile that is switched off or not defined is reported as not usable
- `--timeout <seconds>` (default: `SEMANTIC_PREFLIGHT_TIMEOUT_SECONDS`, `10`)
- `--dry-run` (runs the checks, but starts no container and creates no collection)
- `--json`

### Behavior

1. Validates semantic profile configuration.
2. Resolves the selected/default profile's embedding and enrichment metadata.
3. Sends an embedding smoke and checks vector dimension against the active profile.
   For a Voyage profile it only checks that Voyage is allowed and its key is set.
4. Sends an enrichment chat smoke using the configured chat model. If the profile
   switches summaries off or names no summary endpoint, it reports that instead.
5. Checks Qdrant reachability.
6. If Qdrant is reachable, validates Qdrant collection existence, namespace identity, vector dimension, and distance metric.
7. If Qdrant is down and autostart is enabled, starts Qdrant via Docker Compose and repeats steps 5 and 6.
8. If the collection is the only thing missing, creates it.
9. With `--json`, reports API-key env-var names and presence for both enrichment and embedding.
10. Prints actionable status, a structured blocker when semantic vector writes are blocked, and next steps.

For the default `oss_high` profile, the docs contract is:

- enrichment defaults to `SEMANTIC_ENRICHMENT_BASE_URL=http://ai:8002/v1`
  with `SEMANTIC_ENRICHMENT_MODEL=chat`
- embeddings default to `SEMANTIC_EMBEDDING_BASE_URL=http://ai:8001/v1`
  with `Qwen/Qwen3-Embedding-8B`
- `VLLM_SUMMARIZATION_BASE_URL` and `VLLM_EMBEDDING_BASE_URL` are compatibility shims only

### Exit Semantics

- Non-strict mode: command can succeed with warnings.
- Strict mode: command fails when the structured blocker says semantic vector writes are not allowed.

## `mcp-index index check-semantic`

`mcp-index index check-semantic`

This command renders the same active-profile semantic preflight contract as
`setup semantic` for the default profile. It starts no Qdrant, creates no
collection and runs no index. It reports:

- enrichment chat smoke status
- embedding vector dimension validation
- Qdrant collection validation
- metadata-only API-key presence
- the structured blocker and whether the active profile can write semantic vectors

## Reindex Semantic Build Notes

When `reindex` runs with semantic indexing available, the build order is:

1. lexical/chunk persistence
2. authoritative summaries
3. semantic vector writes

If summaries are missing or preflight blocks the active profile, semantic
vector writes are skipped while lexical indexing may still complete. The
response reports additive semantic-stage metadata such as summaries written,
semantic vectors written, semantic blocked state, and semantic failure details.

`write_summaries` remains a summary-only tool and `summarize_sample` remains a
diagnostic/manual sample tool. Neither one is a substitute for the strict
full-sync semantic vector stage.
