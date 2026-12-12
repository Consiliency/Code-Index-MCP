# Explicit lexical-only deployment

Finding 8, 12 December 2026. Base `a178e8a83e4d33dc49d0ff933867f9696f91537c`.

## Failure and intended behavior

The CLI enables semantic search by default and bootstrap reads the raw flag
independently. A lexical rebuild can then acquire a semantic lease and fail
when the provider correctly refuses to initialize. A manager can also attach
a semantic registry to a disabled dispatcher, exposing it to the watcher.
The optional cross-repository coordinator attempts its own default reranker.

1. Resolve effective inference settings before constructing services. Distinguish
   an absent deployment profile from explicit `lexical_only`. Keep the legacy
   defaults when absent, apply environment-specific precedence, and treat the
   tracked native file's semantic default as a default. Reject explicit requests
   for semantics, strict semantics or learned reranking under `lexical_only`.
2. Use the decision for environment settings, registered bootstrap, local STDIO
   initialization and direct dispatcher construction. Keep disabled dispatchers
   free of semantic owners. Skip learned reranker and automatic summary setup
   under the lexical profile. Leave search, sync, publication and HTTP routing
   unchanged. Propagate required semantic errors on enabled deployments.
3. Exercise Click sync and STDIO tool calls on a disposable Git repository
   and real SQLite generations. Remove the suite's semantic override. Forbid
   provider construction and leases, check lexical hits and semantic refusal,
   and cover conflicts, prefixes, legacy defaults and a failing semantic owner.

Use the existing Python 3.14 environment and serial focused tests after checking
shared capacity. No downloads, services, models, builds or installed-wheel
qualification. Reverting this change requires no registry or schema migration.

## Decisions and checks

- Resolve the environment-specific key before the generic key. For the
  deployment selector, accept the full-key prefix (for example,
  `MCP_TEST_MCP_DEPLOYMENT_PROFILE`) first, then `MCP_TEST_DEPLOYMENT_PROFILE`,
  then `MCP_DEPLOYMENT_PROFILE`. Keep the separate commercial opt-in unchanged.
- Under explicit `lexical_only`, reject an enabled semantic or strict flag,
  enabled reranking, a selected reranker other than `none`, and direct requests
  for semantic initialization or a reranker. The tracked native default cannot
  enable inference. Process and local override files still count as explicit.
- The Python dispatcher keeps its enabled default outside this profile.
  Stateless constructors read the process environment without loading native
  checkout paths. Settings continue to load local files when enabled.
- The offline check passed 79 tests, including 18 in `tests/test_lexical_profile.py`
  and the existing deployment, environment, bootstrap construction and dispatcher
  registry checks. The fixture substitutes a document plugin and invokes the
  CLI and STDIO tools in process. Installed commands and wire transport remain
  outside this check.
