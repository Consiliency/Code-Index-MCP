# Query freshness plan · December 12

Finding 7 concerns searches and symbol lookups admitted at clean commit A when a live rebuild for clean commit B begins during dispatch. The published generation still describes A. Both hits and misses must identify A and the live target B, or refuse the read.

1. Reproduce the overlap with a temporary Git repository, local registry and published index. Pause dispatch with events, advance the checkout, then hold a real staged build before publication while the query returns.
2. Return the final readiness observation from validation of the original registration, generation and indexed commit. Keep the Boolean check available for existing callers. Preserve the request snapshot during admission and bypass it for the final observation.
3. Use that observation in Python and STDIO search and lookup responses, including misses. Keep coverage and retrieval metadata and the existing ready response shapes. Refuse unsafe reads after publication, checkout dirtiness or loss of the live owner.
4. Run narrow serial Python 3.14 checks for the overlap, refusal paths and existing retrieval and rebuild behavior. Leave the HTTP gateway unchanged and identify any separate cache or response handling needed there.

## HTTP handoff

The gateway admits only ready repositories. Its list and symbol responses cannot carry the STDIO stale envelope. A rebuild can start while awaiting a cache read, even when the generation key stays the same. On both cached and uncached paths, the gateway can call `repo_resolver.fresh_query_readiness(ctx)` and require a non-null result with `.ready` before returning data. Otherwise return the existing 503 retry response. The Boolean `is_current(ctx)` intentionally permits served-stale reads.
