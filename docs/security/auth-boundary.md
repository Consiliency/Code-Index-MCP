# AUTHBOUND FastAPI Auth Boundary

FastAPI protected routes accept only validated JWT bearer tokens. Arbitrary bearer headers are rejected, and no dependency or middleware creates `fallback-user`, grants `admin`, or grants every permission from header presence alone.

The public allowlist is explicit: `/docs`, `/redoc`, `/openapi.json`, `/health`, `/ready`, and `/liveness`. `POST /api/v1/auth/login` and `POST /api/v1/auth/refresh` also work without a JWT; they check the password or the refresh token. All other FastAPI admin/debug routes require validated JWT authentication and then enforce role or permission checks.

Startup and request handling fail closed. Missing or invalid JWT signing configuration, missing default admin password, or weak blocklisted admin password do not enable a permissive mode. When auth state is unavailable, protected routes stay unavailable instead of trusting headers.

The HTTP admin/debug boundary and the STDIO `MCP_CLIENT_SECRET` handshake are separate contracts.

## Local And Ephemeral

The `mcp-index serve` admin gateway defaults to `127.0.0.1`. Users, refresh tokens, sessions,
lockouts and rate-limit state are process-local memory, not durable identity
storage. Restart invalidates existing access and refresh sessions. Multiple
workers or replicas do not share identity or rate limits. This is not a hosted
multi-tenant authentication service. An explicit non-loopback bind requires a
separately secured operator deployment; it is not a fleet-readiness claim.

The production container is an explicit exception: its Gunicorn command binds
`0.0.0.0:8000` inside the container and does not consume `MCP_SERVER_HOST`.
Publish the port on host loopback only, for example `-p 127.0.0.1:8000:8000`,
and use an isolated container network. Do not use host networking or an
unqualified `-p 8000:8000` for the local-only deployment. Other containers on
the same network can reach that listener; authentication is still required.

The `serve` entrypoint disables Uvicorn's implicit proxy-header rewriting.
`MCP_TRUSTED_PROXIES` optionally lists comma-separated proxy IPs/CIDRs. Security
middleware accepts forwarded identity only from a trusted socket peer, walking
the forwarded chain from the right to the first untrusted address. Untrusted,
malformed or unconfigured forwarded headers use the actual peer. Deployments
invoking Uvicorn directly must also set `--no-proxy-headers`; otherwise the
middleware cannot recover a peer address already rewritten upstream.
The production image passes an empty `--forwarded-allow-ips` to Gunicorn so
its Uvicorn worker also preserves the socket peer for this policy.

STDIO's standalone metrics listener is disabled unless `MCP_METRICS_PORT` is
explicitly set. When enabled it binds only `127.0.0.1`; port `0` selects an
ephemeral port. Bind failure is visible and does not claim another process's
listener. The shared process registry receives tool counters. Stopping the
listener closes its socket. The gateway's separate `/metrics` route retains
JWT/bearer authorization; do not expose the standalone listener remotely.

Normal request diagnostics record tool names, counts, duration and exception
types, not tool arguments, query/symbol content or raw provider exception
payloads. Plugin stderr is not a trusted log channel; typed IPC error envelopes
provide diagnostics. Cooperative plugin guards are not hostile-code isolation.
HTTP access logs omit URL query strings, including legacy query-token inputs.
External MCP SDK diagnostics retain event location/severity without replaying
invalid request payloads. `MCP_DEBUG=1` is an exception: STDIO then logs the
first 200 characters of each tool response, which can contain source code.
