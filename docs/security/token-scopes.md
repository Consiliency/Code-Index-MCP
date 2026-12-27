# GitHub Token Scopes & Validation

## Overview

The FastAPI gateway (`mcp-index serve` and the production container) checks `GITHUB_TOKEN` once at startup. The STDIO server and the `mcp-index artifact` commands do not run this check.

The gateway starts without a token. If you set one, a classic token needs the scope `repo`. Version 1.6.0 and older stop at startup with every real token, so leave it unset there.

## Startup Check

`TokenValidator.validate_scopes` in `mcp_server/security/token_validator.py` asks `GET https://api.github.com/user` and reads the scopes in the answer. It waits 10 seconds at most.

| `GITHUB_TOKEN` | Default | With `MCP_REQUIRE_TOKEN_SCOPES=1` |
| --- | --- | --- |
| Unset or empty | Warns and starts | Does not start |
| Classic token with `repo` | Starts | Starts |
| Classic token with other scopes, but without `repo` | Does not start | Does not start |
| Rejected by GitHub, or with a space, a control character or a character outside ASCII | Does not start | Does not start |
| No scopes reported: fine-grained and app tokens, a classic token without any scope, or GitHub gives no usable answer | Warns and starts | Does not start |

Only the value `1` of `MCP_REQUIRE_TOKEN_SCOPES` has this effect. Spaces and line breaks around the token are ignored. When the gateway does not start, the error is `InsufficientScopesError`.

The check wants `contents:read`, `metadata:read`, `actions:read`, `actions:write` and `attestations:write`. These are permissions of fine-grained tokens. For a classic token, `repo` covers all five.

## Access For Artifact Commands

The artifact commands call the `gh` CLI. It uses `GH_TOKEN` or `GITHUB_TOKEN` if one is set, otherwise the account from `gh auth login`. A fine-grained token needs these repository permissions:

- **Contents: read** to list and download release archives, **Contents: write** to publish them.
- **Actions: read** to list and download legacy Actions artifacts.
- **Attestations: read** to download an attestation bundle.

Signing uses the identity of the GitHub Actions workflow, not your token. See [attestation](attestation.md).

## Checking A Token

```bash
gh auth status
```

For a classic token, this shows the scopes that GitHub reports:

```bash
GH_TOKEN="$GITHUB_TOKEN" gh api -i user --silent | grep -i '^x-oauth-scopes:'
```
