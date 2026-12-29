# December 12 index and retrieval implementation

The [implementation plan](../../plans/dec12-implementation.md) starts at
`a178e8a83e4d33dc49d0ff933867f9696f91537c`. This report covers the work
merged to main on December 20, 2026 as `0d2aa64f` (Code-Index-MCP#183) and
identifies remaining qualification work. It grants no change to support tiers,
deployment, default ranking or release acceptance.

## Review map

The numbers identify the architecture review findings. Each row gives
a check a reviewer can repeat or inspect in the repository.

| Findings | Implementation | Regression evidence |
|---|---|---|
| 1, 2, 26 | NUL-delimited Git inventory, rename and copy handling, policy changes, scoped revision checks, complete staged source coverage | [Publication tests](../../tests/test_git_inventory_publication.py) compare copied and fresh generations and simulate lost parser capability. [Coverage repair](../../plans/dec12-mixed-coverage.md) restores verified source renderings. |
| 3, 4, 25 | Refresh Git state at sync, honor forced sync, refuse unknown branches and unsupported scoped targets, recheck automatic admission after queuing | [Sync results](../../tests/test_repository_sync_outcomes.py), [Python scope](../../tests/test_python_reindex_scope.py) and [poller](../../tests/test_ref_poller.py) |
| 5, 6, 12–15, 27 | Literal FTS terms, typed failures, mode conflict and unsupported filters, bounded reranking, correct lightweight paths and HTTP cache identity | [Retrieval contract](../../tests/test_retrieval_contract.py) and [HTTP](../../tests/test_gateway_search_contract.py) cover errors, cache order, locations and requested scopes. |
| 7 | Final check for hits and misses, including HTTP cache hits and rebuilds | [Event-controlled overlap](../../tests/test_query_freshness.py) distinguishes served stale data, current reads and retries. |
| 8–10 | Disable provider setup in explicit lexical-only mode. Recover semantic reads after transient failure and preserve readers during cold generation copies. | [Deployment profile](../../tests/test_lexical_profile.py), [semantic identity](../../tests/test_semantic_query_identity.py) and [storage](../../tests/test_v13_data_storage.py) |
| 11 | Publish registered issue imports through the leased generation and keep separate issue identities | [Operator guide](../guides/history-import.md) and [history tests](../../tests/test_history_issue_storage.py) |
| 16–19 | Use registered worker ownership, preserve qualified Python methods and scope repository-specific reductions to a committed marker | [Language order](../../tests/test_language_routing.py), [qualified symbols](../../tests/test_qualified_symbols.py) and [bounded paths](../../tests/test_bounded_path_policy.py) |
| 20, 30 | Preserve point-to-chunk identity, eligible file spelling, selected span, symbol, private scoring text and source records through output | [Lexical ownership](../../plans/dec12-lexical-rendering.md) and [semantic identity](../../tests/test_semantic_query_identity.py) |
| 21 | Remove answer-specific bonuses and synthetic source attribution. Verify recipe, provider identity, point set and finite candidate scores. | [Ranking tests](../../tests/test_general_retrieval_evidence.py) and [provider gate](../../tests/test_retrieval_provider_gate.py) |
| 22, 23 | Exclude staged paths from long-lived caches. Count published SQLite rows. Scope deletion work to the owning collection. | [Vector lifetime](../../plans/dec12-vector-lifetime.md). **Partial for 23.** Unresolved external obligations remain recorded. Reclamation requires proof of ownership and reader retirement. Since December 25, `mcp-index repository collections list` shows which collections were created on this machine and are retired, and `collections delete` removes collections by exact name. |
| 24 | Report whether the summary writer, sampling or provider is unavailable | [Refusal checks](../../tests/test_summary_availability.py). Hosted model capability remains unverified. |
| 28, 29 | Index compatible FTS owner layouts, skip redundant deletes and add literal and leaf symbol probes | [Shard measurements](../../plans/dec12-fts-writes.md) and [symbol measurements](../../plans/dec12-qualified-symbols.md) count SQLite operations. No whole-repository speed claim. |

## Local observations

A temporary Git repository exercised registration, a full sync, a Unicode
filename edit and a rename with a space. Incremental sync reported two
updates. A second forced full sync agreed on ten file paths and hashes,
eleven symbols, eleven chunks and ten lexical rows. Foreign keys checked
clean. A forced sync on a topic branch exited 1 without changing the recorded
commit.

A locked non-editable development install on Linux x86-64 and Python 3.14.10
served both 2025-11-25 and 2026-07-28 STDIO sessions. Each exercised a
lexical hit, a true miss, qualified lookup, conflicting modes and semantic
unavailability. The replies matched the advertised schemas. This was a small
disposable fixture with one language worker. It did not run the full release
pipeline. The installed adapter also passed the suppressed and emitting
mechanics tests. Those offline checks do not establish native client behavior.

The [offline comparison](../../plans/dec12-lexical-comparison.md) reproduces
the archived path baseline. Its MRR of 0.329 remains below the existing 0.35
floor. Fielded retrieval improved recall at 50 and lost top-ten ranking
quality on these 40 queries. Keep learned ranking opt-in. The ten holdouts
were excluded. No provider quality, cost or latency was measured.

## Operator and release checklist

- Issue fuzzy and semantic searches separately. A conflict returns
  `semantic_mode_conflict`. Retry a failed backend only after checking
  readiness. An empty successful result is different from a failed search.
- Rebuild previously stale generations and ownerless Python symbol rows.
  Re-import historical items that only existed in a detached database.
  Preserve old generations, imports, unresolved vector ledgers and reader
  leases until recovery and retirement are verified.
- Rebuild vectors using `source-evidence-v2` before comparing against the new
  fingerprint. An old collection with matching dimensions is insufficient.
  Test migration and representative cold and warm performance before rollout.
  Older databases may pay a one-time indexing cost. Legacy layouts can use
  slower paths. Large-file chunk selection still needs profiling.
- Keep the [v14 ledger](V14_EXECUTION.md) open for original evidence custody,
  a new PMCP checkpoint, native MEASURE and separate PROGRESS disposition,
  independent review of the candidate and publication. The current code
  does not inherit the historical v1.6.0 delivery evidence.
- Run the protected gates, complete supported-platform validation and measure
  repository-scale churn before promotion. No changes to CI, signed evidence,
  frozen scores or dependency pins are part of this work.
