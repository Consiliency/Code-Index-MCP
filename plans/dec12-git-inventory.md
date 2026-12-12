# Git inventory and staged publication integrity

Base `a178e8a83e4d33dc49d0ff933867f9696f91537c`. Scope covers review findings 1, 26 and manager admission for 2.

1. Parse binary NUL-delimited Git records with filesystem decoding, including both rename and copy fields. Keep policy basenames before suffix filtering. Use bounded Git execution, propagate cancellation and force safe recomputation on malformed or unavailable inventories.
2. Bind scoped callbacks to the admitted generation, branch and published commit before starting a stage. Keep the final Git check and artifact verification.
3. Derive the admitted regular sources from the committed snapshot using the existing admission predicate. Reconcile copied rows and verify paths and normalized hashes before publication. Preserve imported data and explicit grammar deferrals. Refuse incomplete stages.
4. Run serial targeted tests with capped resources. Use tiny Git commits, deterministic admission barriers and fresh versus copied SQLite comparisons for paths, hashes, definitions and text. Exercise failure, policy, plugin and grammar transitions. Report any unverified surfaces.
