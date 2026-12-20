# Lexical hit rendering · December 12

Starting point `af7ae73f`. Keep the published database read-only and leave
owner joins, write cleanup and schema changes to the integration work.

1. Reproduce a source and a retained note sharing one path, two history
   documents sharing line one, a stale auxiliary hit, an integer legacy
   BM25 row and a reversed FTS column layout in disposable SQLite stores.
2. Read structured generations through `fts_code`, including misses. Use
   `bm25_content` only for legacy stores. Derive the content column from
   the actual layout and keep file-only hits usable without chunk tables.
3. Restrict chunk ranking to the matched rendering. Use the selected body,
   span, symbol and optional source records together through reranking and
   STDIO. Resolve symbol hits through their stored links and verify qualified
   names. Never infer source records from an overlapping line.
4. Run narrow serial Python 3.14 tests with local doubles for reranking and
   in-process STDIO. Check private fields, compatibility, formatting and
   whitespace. Exclude live services, existing indexes and broad suites.

## Result

All six initial regression cases failed on the starting revision and passed
after the repair. Structured searches respect a generation miss even if
an auxiliary table still has a match. A missing structured table remains a
reader error. The legacy path keeps file-only excerpts for integer keys.

The reader compares the selected FTS text with the writer's retained and
combined renderings before ranking chunks. This works across insertion
orders and preserves the old combined form. The selected chunk supplies
the private body and the optional records together. File-only reranking
uses the bounded FTS excerpt. Direct symbol hits require a unique linked
chunk for enrichment. Python method owners come from the linked symbol.

When both renderings have identical bytes, inventory and lookup reserve
one copy for the retained document and a second for source. Lookup checks
the owner across result pages. A single retained copy survives deletion.
Legacy auxiliary BM25 tables use their own filepath or file ID columns
on replacement. The extra per-file work on shared paths was not benchmarked.

The initial serial Python 3.14 run passed 72 focused tests across retrieval,
generation readers, qualified symbols, source filters, dispatcher routing,
legacy BM25 and the chunk scheme guard. This included two further cases
for missing and ambiguous symbol links. Black passed on changed dispatcher
ranges and the other four Python files. The existing vector deletion
formatting difference is outside this change. Import order and whitespace
checks passed.
