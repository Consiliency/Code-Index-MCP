# Code-Index-MCP Deployment Guide

This guide describes the supported deployment surfaces for the current
Code-Index-MCP local-first product contract. It is not a managed-service or
orchestrator handbook. Operators remain responsible for environment setup,
promotion, rollback, observability, and repo-readiness remediation.

## Supported deployment surfaces

The supported deployment surfaces are:

- local checkout plus `uv sync --locked`
- the published package `index-it-mcp`, currently `1.6.0`
- the container image `ghcr.io/consiliency/code-index-mcp`, pinned by the digest
  in the `image-reference.txt` asset of the release (see `docs/DOCKER_GUIDE.md`)

These are the only supported deployment surfaces referenced by the GAOPS
operator path. For executable procedures, use:

- `docs/validation/ga-readiness-checklist.md`
- `docs/operations/deployment-runbook.md`
- `docs/operations/observability-verification.md`

`docs/validation/ga-operations-evidence.md` is the record of one check in April
2026, like `ga-governance-evidence.md` and `ga-e2e-evidence.md` beside it. Keep your
own results in your own deployment log.

## Operator-owned responsibilities

This repository remains local-first and operator-owned. Operators own:

- environment preparation and dependency installation
- release qualification against the required gates
- preflight execution with `./scripts/preflight_upgrade.sh /path/to/staging.env`
- observability verification, rollback, and incident handling
- repo registration, allowed-roots policy, reindex, and readiness remediation

The topology contract remains: many unrelated repositories, one registered
worktree per git common directory, tracked/default branch indexing only, and
`index_unavailable` with `safe_fallback: "native_search"` until readiness is
`ready`. One exception: while a live rebuild indexes a newer commit, query tools
serve the published index, labelled `stale_commit` (see
`docs/SUPPORT_MATRIX.md`).

## Release and support posture

The product-level posture remains `public-alpha` / `beta`, not `GA`.
Row-level support facts live in `docs/SUPPORT_MATRIX.md`, using the shared
labels `public-alpha`, `beta`, `GA`, `experimental`, `unsupported`, and
`disabled-by-default`.

## Security Best Practices

### 1. Authentication and Authorization

Set `MCP_CLIENT_SECRET` to require a handshake from STDIO clients. It does not
protect the HTTP admin gateway (`mcp-index serve`), which needs `JWT_SECRET_KEY`
(at least 32 characters) and `DEFAULT_ADMIN_PASSWORD`, and accepts only its own
JWTs. Keep bearer tokens, GitHub
tokens, and release credentials outside the repository and inject them through
the operator-owned runtime environment.

### MCP Access Controls

Set `MCP_ALLOWED_ROOTS` to the smallest set of repository roots that clients need.
Search, symbol and graph answers then leave out files outside it, and paths
outside it are refused. A registered repository outside the roots can still be
selected by name or ID, reindexed and summarized, so unregister what clients must
not use. Separate roots with `:` (`;` on Windows). If the variable is unset,
answers are not limited, and STDIO accepts paths inside `MCP_WORKSPACE_ROOT` or
else the working directory. See [the path guard](security/path-guard.md).

### 2. Input Validation

Treat repository paths, environment files, and release parameters as boundary
inputs. The preflight checks only the JWT secret, CORS origins, rate limit and
admin password of the environment file. Check the rest yourself before promotion.

### 3. Rate Limiting

The HTTP gateway limits each client address to `RATE_LIMIT_REQUESTS` (default
100) per `RATE_LIMIT_WINDOW_MINUTES` (default 1). Each process counts for itself,
and STDIO has no limit. Use the hosting layer for stricter or shared limits.

### 4. Network Security

Keep administrative surfaces bound to trusted networks or local operator
sessions. Do not expose unauthenticated MCP or FastAPI endpoints directly to
public networks.

## Qualification and rollback

Before promotion, operators should:

1. confirm that the required GitHub checks passed on the commit to deploy
2. confirm that the branch they deploy from is protected
3. run their own end-to-end check of the build: a registered repository is `ready` and
   answers a search
4. run the GAOPS preflight and observability procedures

Rollback stays environment-specific but always remains operator-owned. If the
promoted build weakens readiness, observability, or support-boundary behavior,
restore the prior known-good package or image, rerun preflight, and record the
result in your deployment log.

## Unsupported assumptions

This guide intentionally does not promise hosted repair flows, delegated index
ownership, or infrastructure automation beyond the evidence-backed operator
path in the runbook. If your environment depends on broader infrastructure
patterns, treat that as out of scope for the current GAOPS contract and keep it
out of release evidence.
