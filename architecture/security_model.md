# Security Model

## Overview
The MCP server is made for local use by one trusted user. This document lists the controls that exist in the code. Details are in [docs/security/](../docs/security/).

## What Is Indexed and Exported

The same rules apply when an index is built and when it is exported:

- `.gitignore`, including nested files
- `.mcp-index-ignore`
- built-in patterns, which also apply without a `.mcp-index-ignore` (a `!` line in that file can lift one), for example:
  ```
  *.env
  .env*
  *.key
  *.pem
  *.p12
  *secret*
  *password*
  *.credentials
  config/secrets/*
  .aws/*
  .ssh/*
  ```
- symbolic links are not followed

These rules look at file names only. **The content is not scanned: a credential in an ordinary source file is indexed and exported.** Check an index before you share it. See [IGNORE_PATTERNS_BEHAVIOR.md](../docs/IGNORE_PATTERNS_BEHAVIOR.md).

The export (`mcp_server/artifacts/secure_export.py`) writes a filtered copy of the database and prints how many files were included and excluded.

## Access

### STDIO
The client starts the server as its own process. There are no users or roles. If `MCP_CLIENT_SECRET` is set, a client must first call the `handshake` tool with that secret.

`MCP_ALLOWED_ROOTS` limits the paths that tools accept and the files that answers show. A registered repository outside it can still be selected by name or ID, reindexed and summarized. See [path-guard.md](../docs/security/path-guard.md).

### HTTP gateway
It does not start without `JWT_SECRET_KEY`, and it needs `DEFAULT_ADMIN_PASSWORD` to create the admin user.

- **Authentication**: JWT bearer tokens; an access token is valid for 30 minutes, a refresh token for 7 days (`ACCESS_TOKEN_EXPIRE_MINUTES`, `REFRESH_TOKEN_EXPIRE_DAYS`)
- **Roles**: `admin`, `user`, `readonly`, `guest`
- **Allowed roots**: `MCP_ALLOWED_ROOTS` limits search, symbol and graph answers; without it there is no limit
- **Rate limit**: 100 requests per minute and client address (`RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW_MINUTES`)
- **Request size**: at most 10 MB
- **Address**: `mcp-index serve` listens on `127.0.0.1` by default, without TLS
- **Security events**: kept in memory; admins read them at `GET /api/v1/security/events`

If `GITHUB_TOKEN` is set, the gateway checks its scopes at startup; see [token-scopes.md](../docs/security/token-scopes.md).

Users, sessions and events are lost on restart. See [auth-boundary.md](../docs/security/auth-boundary.md).

## Shared Index Artifacts

The attestation of an artifact is verified on upload and download. `MCP_ATTESTATION_MODE` is `enforce` by default; `warn` and `skip` weaken this. See [attestation.md](../docs/security/attestation.md).

## Plugins

By default each plugin runs in its own process with read access to the workspace, no write access, no network, no environment variables, and at most 30 seconds of CPU time and 2048 MB of memory per process.

These limits are Python guards, not an operating system sandbox: do not run plugins you do not trust. `MCP_PLUGIN_SANDBOX_DISABLE=1` removes them. See [sandbox.md](../docs/security/sandbox.md).

## Data Protection

- The index is not encrypted. Protect it with file permissions or disk encryption.
- Text that looks like a credential is redacted in HTTP error answers and in many error messages, not in the index or in search results.
- The server sends no usage data. Recording of summary calls, which contain source code, is off unless `MCP_BAML_TELEMETRY` is `low`, `medium` or `high`; see [SUPPORT_MATRIX.md](../docs/SUPPORT_MATRIX.md).
- Semantic search sends code to the configured embedding and summary services and stores it in Qdrant. `SEMANTIC_SEARCH_ENABLED=false` turns this off.

## Dependencies

`uv.lock` pins the dependencies. Trivy scans run in the CI and container workflows.

## Reporting

See [SECURITY.md](../SECURITY.md).
