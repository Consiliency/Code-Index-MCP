# SQLite shard writes and legacy lexical ownership

Start from `d58c5d1873a7215e7129df1995b5c0fabe91c5b1` for finding 28.

1. Trace the actual dispatcher shard writer against a disposable SQLite store.
   Count FTS clears as the corpus grows and repeat with a prepared full stage
   that already has file metadata. Record the baseline before editing the writer.
2. Resolve lexical ownership by typed file key and rowid. A missing live file
   alone cannot rule out a legacy path row, a soft deletion or a reused ID.
   Check that a fresh shard can avoid scanning earlier content, and that a
   replacement clears previous rows once. Keep existing FTS readers and schema
   versions compatible. Include the old stored path, snapshot path, canonical
   path and relative path when replacing an owner.
3. Keep the file upsert, clear and new shard in one SQLite transaction.
   Preserve the existing chunk scheme, summary rules and document ownership.
   Exercise mixed source and imported history through generation refresh.
4. Check query results and exact row multiplicity for new, repeated, moved,
   removed and failed writes. Include numeric-looking paths, orphan legacy
   records, old databases and unrelated rowid collisions. Compare trace or
   SQLite progress counts on the same writer after the change. Run only
   narrow serial tests in private temporary storage with the locked interpreter.

## Local evidence

The standard internal-content FTS5 layout already stores each untyped file key
beside its rowid. On first mutation the writer verifies this layout and adds
a covering index. SQLite maintains it for all writers within their transactions.
The virtual table and schema version stay unchanged. The first write against
an older populated database pays for index creation. Unrecognized layouts
use a slower lookup through the virtual table's public columns.

The probe used SQLite 3.53.1, one in-memory store per case and the staged
`_persist_index_shard` path inside a connection scope. Each shard had a fixed
one-word source and empty chunks. A progress callback ran every VM instruction
and the trace counted application deletes. The prepared case retained file
metadata for all 129 inputs via `prepare_generation`.

| Prior FTS rows | New file before | New file after | Prepared before | Prepared after |
| ---: | ---: | ---: | ---: | ---: |
| 4 | 937 | 909 | 981 | 945 |
| 8 | 1,029 | 909 | 1,073 | 945 |
| 16 | 1,213 | 1,506 | 1,257 | 1,542 |
| 32 | 1,581 | 909 | 1,625 | 945 |
| 64 | 2,317 | 1,078 | 2,361 | 1,114 |
| 128 | 3,789 | 1,113 | 3,833 | 1,149 |

Each sampled fresh write went from two FTS deletes to zero. Replacing the
last file went from two deletes to one, leaving 129 rows. FTS segment work
varies across writes. The regression test checks trace counts and compares
short windows of VM work. These measurements do not predict full-build latency.
