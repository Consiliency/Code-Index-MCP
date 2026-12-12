# Qualified symbol lookup · December 12

1. Preserve the Python method leaf and declaration span. Send the class owner through both Python shards and the bounded parser, then verify the real sandbox writer and a reopened reader.
2. Keep qualified intent intact. Probe literal names and Python leaf candidates by indexed equality, verify the full owner, and share source-first ranking between lookup and symbol search. Keep bare matches deterministic and distinguish duplicate owners.
3. Separate the permitted dotted and C++ aliases from literal probes. Measure query plans and work as unrelated rows grow. Keep legacy storage readable without a schema version change or a dependency on a custom SQLite function.
4. Run only focused serial regressions against temporary local indexes. Record compatibility limits and measurements here.

## Verification and limits

- On Python 3.14.10 and SQLite 3.53.1, 106 focused tests passed serially. The sandbox indexed files in reverse path order. With those files removed, a fresh dispatcher and both in-process tool handlers returned `Wanted.reset` at line 8. The handlers used a fixture reporting a ready repository.
- `test_indexed_probes_ignore_unrelated_growth` traced lookup SQL, checked `EXPLAIN QUERY PLAN` and counted SQLite VM instructions for the symbol SELECT. At both 14 and 4,110 symbols, `reset` used 309 instructions, `rare` 47, `absent` 25, `Wanted.reset` and `Missing.reset` 43 each, and `NS::rare` 35. Literal and Python leaf probes used `idx_symbols_name`. Only bare lookups added a probe of `idx_symbols_leaf`. These counts exclude Python ranking, fallback and I/O latency. Work still grows with the number of matching leaves.
- The additive partial expression index builds once on writable stores and SQLite maintains it on writes. It needs no new column, schema version or custom function. Read-only stores missing it can still scan for non-Python aliases until a writable open. BM25-only stores retain lexical fallback.
- Python keeps one row per declaration. Old direct-plugin rows with `parent_class` work immediately. Old ownerless rows need reindexing for qualified lookup. Ambiguous Python leaves display their owner, and dispatcher results include `match_count` for multiple matches. Public handlers keep their existing fields. Plain lowercase words still use lexical search, while `def reset` requests symbol search.
