# SQLite source ownership on shared paths

Start from local revision `37e22d8ac44db4bbd115de76180e79a4f6deb5d7`.

1. Reproduce a committed source deletion with a retained document attached to
   the same file. Exercise both a symbol without a code chunk and a symbol
   with one. Check incremental sync and a direct full rebuild independently.
2. Separate permission to move or delete a file from ownership of its source
   data. Preserve the document, its linked symbol and related evidence. Clear
   source metadata, unowned symbols, dependent rows and lexical entries in the
   staged copy. Use existing summary and vector invalidation rules.
3. Check finished generations against the admitted snapshot. Look for code
   evidence even on retained paths. A retained document alone cannot vouch
   for a source at that path. Keep the full source searchable alongside the
   document while both exist.
4. Compare the published rows, lookups and readiness with fresh readers.
   Check that the previous generation stays unchanged. Run narrow serial
   tests with the supplied Python and disposable state, without downloads,
   live backends or changes to installed indexes.
