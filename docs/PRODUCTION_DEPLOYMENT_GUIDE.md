# Production Deployment Guide

This document narrows production guidance to the current evidence-backed,
local-first Code-Index-MCP operator contract. It does not broaden the product
surface beyond what the GA checklist, runbook, and evidence artifacts already
freeze.

## Current production posture

- Product-level posture remains `public-alpha` / `beta`, not `GA`.
- Operators own promotion, rollback, observability, and support triage.
- The supported deployment surfaces are the local checkout, the `index-it-mcp`
  package, currently `1.6.0`, and the `ghcr.io/consiliency/code-index-mcp`
  image, pinned by the digest in the `image-reference.txt` asset of the release
  (see `docs/DOCKER_GUIDE.md`).
- The authoritative procedure sources are
  `docs/validation/ga-readiness-checklist.md`,
  `docs/operations/deployment-runbook.md`, and
  `docs/operations/observability-verification.md`.
- `docs/validation/ga-operations-evidence.md` is the record of one check in April
  2026, like `ga-governance-evidence.md` and `ga-e2e-evidence.md` beside it. Keep
  your own results in your own deployment log.

## Operator-owned production workflow

Use this sequence for production qualification:

1. Confirm that the required GitHub checks passed on the commit to deploy.
2. Confirm that the branch you deploy from is protected.
3. Run your own end-to-end check of the build: a registered repository is `ready` and
   answers a search.
4. Run `./scripts/preflight_upgrade.sh /path/to/production.env` with
   `MCP_ENVIRONMENT=production` set in that file. Otherwise weak secrets are only
   warnings, and a missing admin password is not reported. Also set
   `DATABASE_URL`, `DEFAULT_ADMIN_EMAIL` and `REDIS_URL`: the gateway needs them in
   production, and the preflight does not check them.
5. Run the observability verification procedure.
6. Record the result in your deployment log.

## Readiness and topology expectations

Production support remains local-first and operator-owned:

- many unrelated repositories are supported
- one registered worktree per git common directory is supported
- tracked/default branch indexing only
- non-ready repos must fail closed with `index_unavailable` and
  `safe_fallback: "native_search"` until readiness is `ready`; the one exception
  is a live rebuild for a newer commit, when query tools serve the published
  index, labelled `stale_commit`

These behaviors are part of the frozen support boundary. They are not optional
operator conventions.

## Rollback and incident handling

Rollback remains mandatory whenever the promoted build regresses gate posture,
readiness behavior, observability, or support-boundary accuracy. Restore the
prior known-good package or image, rerun preflight and observability checks,
and correct any contract drift before the next release.

Incident handling also stays operator-owned. Use the deployment runbook to
classify the issue as governance drift, release-surface drift, readiness drift,
or an out-of-scope support request.

## Support boundary

Use `docs/SUPPORT_MATRIX.md` for support labels:

- `public-alpha`
- `beta`
- `GA`
- `experimental`
- `unsupported`
- `disabled-by-default`

Production evidence must not present unsupported or disabled-by-default paths
as release-backed behavior. The same rule applies to any request that assumes a
hosted control plane rather than the current operator-owned deployment model.
