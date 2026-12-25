# December 12 history import plan

Finding 11 starts from local parent `6300ecd8`. The CLI writes a legacy
database even after registration has published a different generation.
Issue chunks currently share one ID per kind across unrelated files.

1. Exercise the CLI with synthetic GitHub responses and a real temporary
   registration. Reproduce the ready miss in a separate registered reader
   and the two-issue identity collision in SQLite.
2. Classify the working directory independently of the GitHub source. Pin
   the registered checkout, recheck after fetching, and use
   `RepoResolver.mutate` with its existing inventory checks and publication
   fence. Confirm the published binding before reporting success. Keep the
   local current.db path for genuinely unregistered directories. Refuse
   unavailable, changed and sibling registrations without falling back.
3. Use a stable repository, issue number and kind key. Migrate legacy
   issue documents inside the import transaction, including issues outside
   the current filter. Invalidate ambiguous or changed enrichment, recording
   pending vector deletions before unlinking. Retain unchanged and unrelated
   evidence. Keep normalized metadata and opt-in learnings only. Import
   provides lexical documents, with any enrichment a separate operation.
4. Test an update to one of two issues, fresh reads, full rebuild, checkout
   isolation, failed publication, rollback and privacy. Run narrow serial
   checks using the supplied Python 3.14 environment with temporary state
   and no external fetches, services, providers or downloads.

Keep the work local. Leave dispatch, gateway, qualification records, signed
manifests, support tiers and release claims untouched.
