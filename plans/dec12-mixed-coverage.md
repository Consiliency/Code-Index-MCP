# Mixed source coverage repair

Base `af7ae73f` is the local integrated commit. Work stays in the SQLite
ownership and preparation methods, the staged source inventory, and focused
SQLite tests. No changes to the schema version, dispatcher, history migration,
or search paths.

1. Reproduce deletion and preparation with text-keyed source rows, identical
   source and document text, and missing full text in a copied generation.
2. Resolve typed owner keys before deciding whether a retained file has
   source evidence. Use bounded lookups or a single pass over FTS. Keep the
   document rendering and its linked rows independent of the source.
3. Validate complete lexical text against the normalized committed digest.
   Recover missing mixed text only from the admitted staged snapshot when
   source ownership is established. Reject unproven coverage and retain
   existing bounded input and grammar deferral behavior.
4. Run focused serial tests with temporary SQLite databases, check the diff
   and commit locally. No live indexes, external services, builds or push.

## Local verification

Seven initial cases failed on the base, including both history imports that
kept a Python symbol but lost the source-only term. The final serial selection
passed 39 cases under Python 3.14.10. It covered the ownership file and
selected staged publication, shard, summary, bounded policy and grammar tests.
One traced refresh of 12 document owners used a single FTS inventory scan.
This was a SQLite control, without full-suite or live-index validation.

The inventory reserves one matching document rendering. An identical second
copy can prove lexical source coverage. A matching document and file hash
alone remain insufficient. Staging can restore text for mixed files with
source evidence and ordinary files missing their lexical row. Repair reads
only the admitted snapshot and checks its normalized SHA-256. A partial
ordinary rendering or an unproven source still blocks publication.
