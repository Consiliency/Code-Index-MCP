# Index integrity, retrieval fidelity and v14 verification

Plan of 12 December 2026. Starting revision `a178e8a83e4d33dc49d0ff933867f9696f91537c`.
The goal is a trustworthy result on the registered checkout. A ready answer must
represent the right commit, the requested scope and the retrieval engine that ran.
The offline verifier must distinguish working software from a qualified release.

## Delivery order and ownership

1. **Index integrity.** Exercise the change detector against real Git trees. Preserve
   both rename paths and policy changes, distinguish a failed inventory from an
   empty one and check the stage against the admitted snapshot. Refuse scoped
   work if the commit changes before admission. Verify CLI refusals and bulk
   sync against fresh state. Preserve imported data, reader pins and ownership
   checks. Compare successful incremental state with a clean rebuild.
2. **Retrieval.** Exercise Python and MCP with distinguishable trigram and vector
   hits. Resolve conflicting flags consistently. Keep the chosen chunk's source
   span and content through reranking and output. Verify lexical-only and
   metadata-filtered cases separately. Do not enable new providers or ranking
   defaults. Keep transport-specific error envelopes intact.
3. **Measurement.** Reproduce duplicate file inflation, then enforce one vote
   per file and channel before fusion. Reject invalid evaluated rankings and
   nonfinite scores. Query the pinned Qdrant client through its supported
   interface. Validate response identity against the frozen snapshot. Preserve
   archived outputs, existing numeric cutoffs and the untouched holdout.
4. **v14 verification.** Preserve the historical WIRE, TOOLS, TASKS and MEASURE
   records. Detect collection drift before long tests. Admit dated successor
   evidence separately. Exercise open, measured decline and delivered adoption
   with independent fixture controls. Incomplete evidence must leave final
   acceptance open. Retain the seven TASKS scopes and deferred July Tasks.

Index, search and verifier work start independently on the same base. The
integration branch owns scoring, CLI changes and cross-component validation.
Keep one writer for shared files, integrate locally in dependency order, inspect
each diff and retest the affected interfaces on the combined tree. Split follow-up
work when it needs a distinct contract or external qualification.

## Validation and release boundary

- Start with a failing control or a source-backed reproducer for each defect.
  Use serial, bounded checks in disposable directories. Observe host and
  cgroup headroom. Use deterministic provider doubles for local tests.
- Run the affected contract suites and formatting checks. Verify archived
  evidence has not changed and list any unavailable gates. Run heavy gates
  only with separate admission or in the normal hosted pipeline.
- Runtime changes require applicable installed-wheel and PMCP verification
  before final compatibility acceptance. A local fixture cannot grant that
  acceptance. The native MEASURE decision requires separate authorized
  observation of the exact pair. Keep controlled beta and the existing
  support matrix until that evidence has been reviewed.
- Preserve rollback by keeping each work package independently reviewable
  and retaining the existing published generation and evidence. No deployment,
  live index migration, external model experiment or release is part of this work.

## Follow-through

After correctness is established, qualify language ownership and capability
selection, fix history and generation lifetimes, and measure storage scans.
Compare fielded lexical retrieval with the installed baseline before evaluating
optional file-level fusion or a bounded reranker. Report regressions, end-to-end
cost and useful spans per token on unseen repositories. These experiments need
a separate decision before any default changes.
