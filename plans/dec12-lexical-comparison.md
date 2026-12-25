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

## Observed results

Run `python -m mcp_server.benchmarks.lexical_comparison` from the checkout
with the pinned Git objects available. The command writes JSON to standard
output. Both the path control and provider gate use the same path ranker.

On Linux with Python 3.14.10 and SQLite 3.53.1, the 872 eligible files at
`f7c060b4f145516a4629338e078d3b8b9c0c406a` produced the table below.
Each budget used an independent query. All 40 main queries returned results
in each condition with no errors. Ten holdouts were excluded. The archived
unbounded path control matched to within 1e-12 on all three measures.

| Input | nDCG at 10 | Recall at 20 | Recall at 50 | Recall at 100 |
|---|---:|---:|---:|---:|
| Paths and names | 0.3699 | 61.25% | 68.75% | 70.00% |
| Source body | 0.2950 | 70.00% | 80.00% | 92.50% |
| Fields and source body | 0.3300 | 68.75% | 87.50% | 95.00% |

At budget 50, 31 path searches exhausted their matches before 50 hits.
Fielded retrieval found more relevant files deeper in the list, while paths
ranked relevant files higher near the top. Keep existing defaults. The next
comparison needs the installed dispatcher and unseen projects before any
decision on fusion or reranking. No vector quality conclusion follows.

Two local executions produced identical JSON with SHA-256
`75538ebbeb9c9cda45ed90c6e561eb7fe7ac6384513278f4efd31eb2601b7622`.
This is a reproducibility check on a single environment.
