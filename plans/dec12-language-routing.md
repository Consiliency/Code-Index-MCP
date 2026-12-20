# December 12 language routing plan

Scope covers findings 16 and 17 of the December 12 architecture review. The
worktree already includes the requested origin/main commit a178e8a8 and four
parent commits. Keep the parent changes intact and commit this work locally.

1. Trace extension lookup from admission and change filtering through lazy and
   eager dispatch. Compare the worker suffix checks and grammar constructors
   with the language registry. Coordinate through the shared registry so the
   Git detector can consume the same mapping without edits here.
2. Reproduce mixed JavaScript, JSX, TypeScript, TSX and Python routing in both
   visit orders. Check cold lookup, warm workers, eviction, case variants and
   the result when a declared owner is absent or rejects a file.
3. Resolve registered paths using the declared owner consistently. Keep
   explicit custom plugin behavior where supported. Ensure TSX reaches its
   own parser, JavaScript can run without TypeScript, JSX belongs to
   JavaScript and Python handles PYW. Preserve unavailable grammar outcomes,
   backpressure and existing support tiers.
4. Run focused serial checks with isolated temporary state and existing
   dependencies only. Exercise real parser and indexing behavior wherever
   local grammars permit, compare symbols and spans, and record any missing
   runtime coverage. Check the diff and report the local commit and results.

Full build publication, Git delta reconciliation and broad suite verification
belong to the integration workstream. No support matrix, manifest, generated
SDK, signed document or deployment changes are planned.
