# Gateway Startup Checklist

- Confirm `JWT_SECRET_KEY` is present, random and at least 32 characters long before startup. A well-known weak value stops startup only with `MCP_ENVIRONMENT=production`.
- Confirm `DEFAULT_ADMIN_PASSWORD` is present and not blocklisted before startup.
- With `MCP_ENVIRONMENT=production`, confirm that `DATABASE_URL`, `DEFAULT_ADMIN_EMAIL` and `REDIS_URL` are set.
- Start the gateway and verify `/docs` renders publicly.
- Verify a protected route such as `/metrics` rejects unauthenticated requests.
- Use validated JWT test tokens for operator smoke checks; arbitrary bearer headers are not valid proof.
- Keep the public allowlist explicit and small.
- Preserve the separate STDIO `MCP_CLIENT_SECRET` handshake contract.

The gateway fails closed when required auth configuration is missing or invalid.
