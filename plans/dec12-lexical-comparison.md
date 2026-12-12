# Offline lexical comparison · December 12

Base `b09dd640`. This exploratory file-ranking diagnostic measures neither the
installed dispatcher nor a rollout gate. Leave the frozen inputs, archived
results, thresholds and production code unchanged.

1. Load the signed evaluation through the existing harness. Select only main
   queries before retrieval and check their labels against the eligible IDs.
   Resolve the full manifest commit locally with replacements and lazy fetch
   disabled. Verify the sorted Git path count and digest, then read those
   exact blobs. Stop on unavailable or inconsistent evidence.
2. Replay the original BM25 path ranker without a cutoff for comparison to the
   archive. Build independent in-memory FTS5 indexes for source bodies and for
   path, intact identifiers, identifier parts, qualified spellings and source.
   Use lexical extraction and equal field weights. Break ties by exact Git path.
3. Run each arm independently at 20, 50 and 100 files. Report candidate recall,
   display quality at ten, budget-limited reciprocal rank and explicit cutoff
   information. Separate exhausted searches from errors. Include failures as
   zeros in all-query means alongside successful-query means and an error ledger.
   Reject invalid evidence, duplicate IDs and nonfinite scores.
4. Check headroom and run only serial synthetic tests with the supplied Python
   environment. Exercise repeatability, frozen source and identity, holdout
   exclusion, real limits, error accounting and missing corpus objects.
   Leave the full comparison to the coordinating agent.
