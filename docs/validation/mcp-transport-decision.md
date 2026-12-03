# MCPTRANSPORT decision

## Current v8 decision

Remote MCP transport is deferred in v8. The supported MCP client transport in
this repository remains `mcp-index stdio`.

`mcp-index serve` and `mcp_server.gateway:app` remain the FastAPI
admin/debug HTTP surface for diagnostics, scripting, health, metrics, and
manual operations. They are not this repository's MCP Streamable HTTP
transport.

## Why v8 defers remote MCP

- The existing FastAPI gateway is an admin/debug surface, not a dedicated MCP
  transport lifecycle.
- Reusing the admin gateway as if it were Streamable HTTP would blur route
  ownership and misstate the supported client contract.
- `MCPAUTH` should not design remote MCP authorization until there is an
  actual remote MCP transport to protect.

## Minimum prerequisites for a future remote MCP phase

- Add a distinct Streamable HTTP endpoint with separate routing and lifecycle
  from the existing admin/debug gateway.
- Add transport-specific tests and client smokes that prove the endpoint works
  as MCP rather than as the admin REST API.
- Keep admin/debug route coverage passing while the new remote transport is
  introduced alongside it.
- Move remote authorization design into `MCPAUTH` only after the dedicated
  transport exists.

## Downstream implication

`MCPAUTH` should document the current state as "no remote MCP auth is
implemented" unless a later roadmap phase adds a dedicated remote MCP
transport first.

<!-- V14 CLAIMS START -->
The [2026-12-03 interim D5 record](../status/MCP_COMPATIBILITY_EVALUATION.md#d5-decision-2026-12-03)
keeps July Tasks deferred. A named remote or multi-principal consumer that
local PMCP and STDIO cannot serve can reopen a distinct Streamable HTTP
design. Require a threat model, origin and bind checks, request and header
validation, scoped per-request authentication, resource and audience binding,
retry safety and isolation before a support claim.

Defer subscriptions and list changes until a named opt-in consumer needs a
changing advertised surface. Legacy sampling requires both capability and
commercial-egress checks. July uses a configured permitted provider or
reports unavailability, with zero server-initiated sampling requests. Roots
and logging expansion, resources and prompts, Skills, Apps, MRTR and
elicitation, and extra tracing remain deferred pending specific demand.

Legacy retirement requires PMCP and other initialized-client usage and
migration evidence, plus an owner-selected migration window. A broken PMCP
boundary holds the affected rollout until a verified consumer fix or explicit
compatibility decision. Cache policy and search warmup retain their current
behavior pending a separate measured owner decision.
<!-- V14 CLAIMS END -->
