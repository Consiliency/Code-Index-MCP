# Security Policy

## Supported Versions

We support security updates for the following versions:

| Version | Supported          |
| ------- | ------------------ |
| 1.x.x   | :white_check_mark: |
| < 1.0   | :x:                |

## Reporting a Vulnerability

We take security seriously. If you discover a security vulnerability, please follow these steps:

1. **DO NOT** describe the vulnerability in a public issue
2. Open a GitHub issue that only asks the maintainers for a private contact. Do not include any details of the vulnerability.
3. Send the details to that contact, with steps to reproduce if possible
4. We'll respond within 48 hours

## Security Measures

### Code Security
- Input validation on all API endpoints
- Path traversal prevention
- SQL injection prevention via parameterized queries
- XSS protection in any web interfaces

### Secret Detection
- Files with common secret names, such as `.env*`, `*.key` and `*.pem`, are not indexed. File contents are not scanned for secrets.
- Text that looks like a credential is redacted in HTTP error answers and in many error messages, but not in search results
- `.gitignore` patterns respected

### Authentication & Authorization
- JWT bearer authentication for the HTTP admin gateway; optional `MCP_CLIENT_SECRET` handshake for STDIO. See [the auth boundary](docs/security/auth-boundary.md)
- Rate limiting on the HTTP admin gateway
- Request validation and sanitization

### Plugin Security
- Plugins run in separate worker processes by default
- CPU and memory limits are set where the platform supports them
- File, network and SQLite guards are cooperative. They do not contain a hostile plugin; run only trusted plugin code. See [the plugin guards](docs/security/sandbox.md)

### Data Protection
- Text search is local. Semantic search, a remote Qdrant, a hosted reranker and published artifacts send data elsewhere; see [Privacy in the README](README.md#-privacy--github-artifact-sync)
- Indexes are not encrypted by this project. Use disk encryption if you need it
- No telemetry or usage tracking

## Security Checklist

Before deployment:
- [ ] Set `JWT_SECRET_KEY` (at least 32 characters) and a strong `DEFAULT_ADMIN_PASSWORD`; the gateway does not start without them
- [ ] Put a TLS proxy in front of the gateway in production; it serves plain HTTP
- [ ] Configure firewall rules
- [ ] Set up monitoring and alerting
- [ ] Review file permissions
- [ ] Collect security events if you need an audit trail: `GET /api/v1/security/events` keeps only the last 1000, in memory
- [ ] Test input validation
- [ ] Scan for vulnerabilities

## Dependencies

We regularly update dependencies to patch security vulnerabilities. Run:
```bash
pip list --outdated
pip-audit
```

## Contact

Use the reporting steps described above.
PGP Key: [Available on request]