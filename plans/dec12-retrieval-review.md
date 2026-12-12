# Retrieval review repairs · December 12

Starting revision `37e22d8a`. Keep the existing API shapes and generation checks.

1. Reproduce a file-level hit for `cat` after an unrelated `concatenate` chunk.
   Match chunks with the file index's FTS5 token rules. Use one selected chunk
   for the excerpt, location, source metadata lookup and private rerank input.
   Keep file-only and legacy BM25 results usable.
2. Distinguish a missing generation FTS table, unsupported queries and failed
   branches from a completed miss. Retain strong negative FTS5 scores. Exercise
   retries, timeouts and runtime changes to weights and enabled methods through
   warmed repository engines and the HTTP cache.
3. Skip HTTP semantic cache reads and writes. Check semantic evidence and
   profile identity again before returning hits or misses. Check relative
   HTTP paths against the selected repository on fresh and cached responses.
4. Use serial, narrow Python 3.14 checks with disposable SQLite stores,
   deterministic doubles and in-process HTTP calls. Leave live services,
   published indexes, installed artifacts and broader qualification untouched.

## Outcome

The regression controls failed on the starting revision. The repair uses
an in-memory FTS5 table for each candidate file with chunks. It keeps the
published database read-only and returns a bounded excerpt from the chosen
chunk. The additional cost on large files has not been benchmarked.

HTTP hybrid search uses lexical branches. A branch error or timeout rejects
the query. Standalone hybrid callers can still get uncached lexical hits if
an optional semantic branch times out. HTTP semantic requests bypass the
query cache and compare the admission evidence with a fresh observation.

Serial Python 3.14 checks passed in two batches, with 62 HTTP and path checks
and 45 retrieval, generation reader and related compatibility checks. Black,
isort and whitespace checks passed. These targeted runs omit suite coverage,
installed-runtime qualification and live providers.
