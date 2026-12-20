# Retrieval fidelity plan · December 12

1. Resolve search modes before dispatch. Python and STDIO will return `semantic_mode_conflict` for simultaneous fuzzy and semantic flags, matching admin. Callers should select one flag or issue two searches. Preserve readiness and post-read checks for valid searches. Explicitly refuse unsupported lightweight modes and filters.
2. Treat ordinary code terms as literals in FTS. Separate backend failures from successful empty searches and preserve filter scope. Keep existing storage and semantic reader interfaces.
3. Normalize the selected point or chunk once. Carry its body privately through bounded reranking, apply the display limit last, and retain first-stage order on fallback. Preserve public schemas, semantic provenance, legacy points and summary behavior.
4. Verify with narrow serial tests on locked Python 3.14 using local SQLite, recording doubles and in-process handlers. Cover punctuation, errors, mode conflicts, filters, real payload shapes, exact rerank documents and privacy. No live dependencies or changes to signed contracts.

## Implemented contract

- Conflicting flags are rejected before engine selection. The lightweight dispatcher reports `unsupported_search_mode` or `unsupported_search_filters`. Trigram search also refuses source filters. A tokenless lexical query returns `unsupported_query`. A failed lexical reader returns `search_failed`. Existing index and semantic readiness refusals still apply.
- With reranking active, request up to two extra candidates per displayed result, capped at 50 extra. Keep the complete selected body private. Semantic excerpts show at most five lines and 1,000 characters. Language is additive on Python matches and semantic STDIO rows.
- Storage continues to receive FTS5 expressions and metadata filters. Semantic filtering requires the vector reader to honor source chunk IDs before its limit and propagate failures. HTTP-specific routing and status translation remain separate.

## Follow-up on answer-specific ranking

Hold the archived evaluation and threshold decisions fixed. Remove named
implementation bonuses, canned descriptions and benchmark-specific query
expansion. Keep path overlap as a lexical signal. Prefer corroboration from
the actual declaration, content or snippet. Exercise renamed code and empty
namesakes in separate project layouts, along with the original ordering tests.
Record the changed embedding recipe in profile compatibility and require
rebuilding old vectors. This change makes no claim about new provider scores.

## Evaluation review on `eb2fd46d`

- Before building live arms, recompute the configured default production
  profile with the same registry as the indexer. Its fingerprint includes
  `source-evidence-v2`. An operator's `EXPECTED_PROFILE_FINGERPRINT` must agree
  with that fingerprint. Verify the query adapter, model or served alias, and
  vector dimension against this profile. An unavailable or incompatible
  profile leaves only lexical results. Offline runs skip profile resolution.
- Require a nonblank string `point_set_id` even without an operator pin.
  Recheck the original collection binding after the run.
- Record the provider, model ID and revision reported by the reranker probe.
  A missing identity disables that arm. Missing or changed identity on a
  measured response invalidates the run before the driver writes a verdict.
  Per-channel diagnostics compare independent arm rankings. Fused calls issue
  their own dense queries, so these comparisons cannot reconstruct a fusion.
- Treat a file summary's synthetic symbol as filename evidence only. Keep
  actual declarations, including ones named after their files. Apply the
  overlap factor by multiplication for positive scores and division for
  negative scores, leaving zero unchanged.

Use deterministic provider replies and temporary outputs to exercise these
cases. Keep historical results, frozen thresholds, holdout and release gates
unchanged. Live provider quality and latency remain unmeasured by these tests.
