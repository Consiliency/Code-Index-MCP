# Inference Deployment Profiles

This guide describes the four supported **deployment profiles** for semantic and
reranked search, when to use each, the degradation policy when a provider is
unavailable, and the egress disclosure for each posture.

> **Experimental.** Semantic (dense/hybrid) and reranked search remain
> **EXPERIMENTAL**. The rollout gate has not passed (verdict `dark_opt_in`, see
> [the report](../status/INFERENCE_ROLLOUT.md)). Semantic search is nevertheless
> on unless `SEMANTIC_SEARCH_ENABLED=false` or the profile is `lexical_only`.
> Reranking is off unless `RERANKER_TYPE` is set.

The profile contract is defined declaratively in
`mcp_server/config/settings.py` (`DeploymentProfile`, `DeploymentProfileContract`,
`DEPLOYMENT_PROFILES`, `resolve_deployment_profile`, `apply_degradation_policy`).
Resolving or degrading a profile is pure configuration: it constructs no
provider, performs no network I/O, and never touches a Qdrant collection.

## Selecting a profile

Set `MCP_DEPLOYMENT_PROFILE` to one of the names below. `commercial` also needs
`MCP_ALLOW_COMMERCIAL_EGRESS=1`.

If the variable is unset, no profile limits apply: a configured hosted embedding
or summary endpoint receives source code without an opt-in. Only the `voyage`
reranker is refused. With `lexical_only`, the server does not start if
`SEMANTIC_SEARCH_ENABLED`, `SEMANTIC_STRICT_MODE`, `RERANKING_ENABLED` or a
`RERANKER_TYPE` other than `none` is set on.

## The four profiles

| Profile | Embedding provider | Reranker path | Learned models | Commercial egress |
|---|---|---|---|---|
| `standalone_local` | local OpenAI-compatible (optional) | in-process (FlashRank / cross-encoder) | yes; reranking is opt-in | No |
| `fleet_local` | private OpenAI-compatible / ai-stack endpoint | `EndpointReranker` (`rerank.v1`), only from your own code | yes | No |
| `commercial` | Voyage AI | Voyage; Cohere `/v2/rerank` adapter only from your own code | yes | **Yes — opt-in only** |
| `lexical_only` | none | none | **none** | No |

### `standalone_local`

Optional local/in-process inference. Reranking uses the in-process FlashRank or
cross-encoder reranker, selected with `RERANKER_TYPE=flashrank` or
`cross-encoder`; neither is an implicit default. In code,
`RerankerFactory.create_standalone_reranker` also requires
`standalone_profile=True`. Embeddings come from the endpoint you configure.
**No commercial egress**, within the limits under
[Egress disclosure](#egress-disclosure).

**Use when:** you want on-box inference with no external calls and are willing to
carry the heavier local model dependencies.

### `fleet_local`

Endpoint inference against a **private** OpenAI-compatible / ai-stack endpoint:
OpenAI-compatible embeddings, backed by Qdrant. No server setting connects a
rerank endpoint: `EndpointReranker` (`rerank.v1` wire contract) needs a transport
passed in code. **No commercial egress**, within the limits under
[Egress disclosure](#egress-disclosure).

**Use when:** you run a private inference stack (e.g. vLLM) and Qdrant, and want
quality inference without sending code off your fleet.

### `commercial`

Commercial endpoint providers: Voyage AI embeddings and/or Voyage reranking
(`RERANKER_TYPE=voyage`). `RERANKER_TYPE=cohere` disables reranking; the Cohere
`/v2/rerank` adapter works only from your own code. **This profile sends your
source code to a third-party commercial API.** It is **opt-in only** and is
visibly marked as source-code egress.

**Selecting the profile requires the opt-in.** In code,
`resolve_deployment_profile("commercial")` raises `CommercialEgressNotOptedIn`
unless you pass `allow_commercial=True`. No degradation fallback ever escalates
*into* it. An unset profile is not protected this way; see
[Selecting a profile](#selecting-a-profile).

**Use when:** you have explicitly accepted source-code egress to a commercial
vendor and want their hosted model quality without running your own stack.

### `lexical_only`

No learned-model dependency at all: BM25 / symbol search only. This is the
**dependency-free** path and the safe degradation target. No embedding provider,
no reranker, no commercial egress.

**Use when:** you want zero learned-model dependencies, or as the guaranteed
fallback when inference providers are unavailable.

## Degradation policy

`apply_degradation_policy(contract, probe=...)` is a helper for your own code. The
server does not call it: a provider outage does not change the active profile, and
a `semantic=true` query that fails returns `semantic_search_failed` instead of
lexical results. The `probe` is a caller-supplied check that raises when the
profile's inference provider is unavailable. The helper then **returns the
profile's declared fallback**, which is always `lexical_only` for the
learned-model profiles.

Guarantees:

- **Documented fallback.** Every learned-model profile falls back to
  `lexical_only`. A fallback **never** escalates into `commercial` (that would be
  implicit egress) — this is asserted in code.
- **Truthful diagnostic.** The returned `DegradationDiagnostic` names the
  **actual path taken**: the requested profile, the active (fallback) profile,
  the failed component, and the reason (e.g.
  `fleet_local -> lexical_only (component 'openai_compatible' unavailable)`).
- **Zero collection mutation.** A fleet/provider outage must **never** corrupt
  collection metadata or trigger collection recreation. The degradation policy is
  pure configuration and touches no collection. This composes with the committed
  behavior from earlier phases:
  - **INFERSAFE** made `ensure_qdrant_collection` fail-closed: `allow_recreate`
    defaults to `False`, an incompatible or unreadable existing collection yields
    `blocked` (never a destructive recreate), and a `blocked` result raises an
    actionable diagnostic at runtime.
  - **EMBEDPROV** enforces no-mutation-on-failure: a provider fault leaves
    collection metadata untouched.
  Together, the helper yields a clean degraded diagnostic and zero collection
  mutation when a provider is down (covered by
  `tests/test_deployment_profiles.py::test_fleet_provider_down_degrades_without_collection_mutation`).

## Egress disclosure

Every profile carries a human-readable `egress_disclosure` string.

- `standalone_local`, `fleet_local`, `lexical_only`: **No source-code egress** —
  inference stays on operator-controlled infrastructure (or is absent). The server
  refuses known hosted model APIs under these profiles. It cannot recognize an
  unlisted provider or a proxy that forwards to one.
- `commercial`: **SOURCE-CODE EGRESS** — source code is sent to third-party
  commercial APIs (Voyage AI, or any hosted API you configure). Opt-in only.

## Using the contract in code

These calls do not change the profile of a running server.

```python
from mcp_server.config.settings import (
    resolve_deployment_profile,
    apply_degradation_policy,
)

# Non-commercial profiles resolve directly.
contract = resolve_deployment_profile("fleet_local")

# Commercial requires an explicit opt-in; otherwise CommercialEgressNotOptedIn.
contract = resolve_deployment_profile("commercial", allow_commercial=True)

# Apply the degradation policy with a provider health probe.
active, diagnostic = apply_degradation_policy(contract, probe=check_endpoint)
if diagnostic.degraded:
    log.warning("inference degraded: %s", diagnostic.actual_path)
```
