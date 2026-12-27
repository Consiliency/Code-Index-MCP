# MCP Configuration Guide

This guide provides comprehensive information on configuring the Code-Index-MCP for different environments and use cases.

> **Stable-surface release status**: This guide targets published `1.6.0` (2026-11-10 UTC).
> MCP STDIO is primary; FastAPI is secondary admin only. The signed `v1.6.0`
> image and the PyPI wheel passed delivered acceptance (overall acceptance is
> partial: PMCP rehearsal and browser were not run). `1.6.0` requires
> `mcp>=2.2,<2.4` and installs in the same environment as PMCP 3.x;
> remove any `mcp<2` pin installed alongside it. Published `1.5.1` caps
> `mcp<2`. `1.2.0`,
> `1.3.0`, `1.3.1`, `1.4.0`, `1.4.1` and `1.5.0` are yanked on PyPI: their `mcp`
> requirement admits 2.x, which cannot start their STDIO server.
> See [release preparation and acceptance](operations/v13-release.md).
> The container image name `ghcr.io/consiliency/code-index-mcp` is a container
> identity surface, not the canonical Python distribution name (`index-it-mcp`).
> Language behavior is defined in [SUPPORT_MATRIX.md](SUPPORT_MATRIX.md). The
> historical pre-GA checklist for `1.2.0-rc8` is
> [validation/ga-readiness-checklist.md](validation/ga-readiness-checklist.md).
> Support tiers for native installs, package installs, Docker, and optional
> extras live in [SUPPORT_MATRIX.md](SUPPORT_MATRIX.md); this guide does not
> imply identical support for every configuration path.

For release containers, replace every `<published-digest>` placeholder below
with the digest from the accepted GitHub release's `image-reference.txt` asset,
or use the Docker installer's generated configuration. The shipped templates use
the published image; set `MCP_DOCKER_IMAGE` to a full digest reference to use
another one. There is no version-tag or `latest`-tag fallback for `1.6.0`.
>
> **Public alpha repository model**: one server can serve many unrelated
> repositories, with one registered worktree per git common directory. Only the
> tracked/default branch is indexed automatically. Indexed MCP search is
> authoritative only when readiness is `ready`; unavailable indexes return
> `index_unavailable` with `safe_fallback: "native_search"`.

## Table of Contents

1. [Understanding MCP Communication](#understanding-mcp-communication)
2. [Environment Detection](#environment-detection)
3. [Configuration Templates](#configuration-templates)
4. [Manual Configuration](#manual-configuration)
5. [Advanced Configurations](#advanced-configurations), including
   [Multi-Repository Setup](#multi-repository-setup)
6. [Troubleshooting](#troubleshooting)
7. [Security Considerations](#security-considerations)

## Understanding MCP Communication

The Model Context Protocol (MCP) uses JSON-RPC over standard input/output (stdio) for communication:

```
┌─────────────┐         stdio          ┌──────────────┐
│   Claude    │ <──────────────────> │  MCP Server  │
│    Code     │    JSON-RPC msgs     │ (Code-Index) │
└─────────────┘                      └──────────────┘
```

**Key Points:**
- No network ports or HTTP servers required
- Direct process communication via stdin/stdout
- Secure by default (no network exposure)
- Works in all environments (containers, WSL, native)

`MCP_CLIENT_SECRET` is a local STDIO handshake guard for `mcp-index stdio`.
The FastAPI gateway uses separate admin/debug bearer token authentication, and
no remote MCP authorization is implemented while remote MCP transport remains
deferred.

## Environment Detection

The setup script automatically detects your environment:

```bash
# Automatic detection and setup
./scripts/setup-mcp-json.sh

# Interactive mode with options
./scripts/setup-mcp-json.sh --interactive
```

On Windows, use `.\scripts\setup-mcp-json.ps1`, or add `-Interactive`.

The result, `.mcp.json`, is your own file: Git ignores it, so it can hold your
paths. To write it by hand, start from a file in `.mcp.json.templates/`, or from
`.mcp.json.example`, which needs the 1Password CLI (`op`).

### Detection Logic

| Environment | Detection Method | Configuration Used |
|-------------|-----------------|-------------------|
| Dev Container | Checks for `/.dockerenv`, `$CODESPACES` or `$REMOTE_CONTAINERS` | `native.json` |
| Docker Available | Checks that `docker ps` works | `docker-standard.json` with a Voyage key, else `docker-minimal.json` |
| WSL | If `docker ps` does not work, checks `/proc/version` for "microsoft" | `wsl-docker.json` if `docker.exe` is found, else `native.json` |
| Native | Default if others not detected | `native.json` |

## Configuration Templates

All repo-shipped MCP client templates launch `mcp-index stdio`. Use
`mcp-index serve` separately only for the secondary FastAPI admin/debug HTTP
gateway, not as MCP client registration.

### Native Python Configuration

**File:** `.mcp.json.templates/native.json`

```json
{
  "mcpServers": {
    "code-index-native": {
      "command": "mcp-index",
      "args": ["stdio"],
      "cwd": "${workspace}",
      "env": {
        "PYTHONPATH": "${workspace}",
        "SEMANTIC_SEARCH_ENABLED": "${SEMANTIC_SEARCH_ENABLED:-false}",
        "MCP_WORKSPACE_ROOT": "${workspace}",
        "MCP_LOG_LEVEL": "${MCP_LOG_LEVEL:-INFO}",
        "DATABASE_URL": "sqlite:///./code_index.db"
      }
    }
  }
}
```

For semantic search with Voyage AI, export `VOYAGE_API_KEY` before you start the client,
or put it in `.env` in the root of a source checkout. The template does not name it,
because a value here, even an empty one, beats the one in `.env`. If your client does not
pass its environment on to servers, add the key to `env`.

**Use Cases:**
- Development containers
- Local development with Python installed
- CI/CD environments

This native template targets the primary MCP STDIO surface. Use
`mcp-index serve` separately only when you need the secondary FastAPI
admin/debug HTTP gateway; it is not the repo's MCP Streamable HTTP transport.
If you enable `MCP_CLIENT_SECRET`, clients must satisfy that local STDIO
handshake guard through the `handshake` tool. It does not configure the
gateway's admin/debug bearer token authentication, and no remote MCP
authorization is implemented in this repo's current transport posture.
For the current named-client and transport matrix, see
`docs/status/MCP_COMPATIBILITY_EVALUATION.md`.

### Docker Minimal Configuration

**File:** `.mcp.json.templates/docker-minimal.json`

Runs `mcp-index stdio` in the published image with the workspace mounted at
`/workspace`, for keyword search without a provider key.

The Docker templates start the server without a registered repository, so searches
return `index_unavailable`. For a ready-to-use Docker setup, use the installer in the
[Docker guide](DOCKER_GUIDE.md).

### Docker Standard Configuration

**File:** `.mcp.json.templates/docker-standard.json`

The same, and passes on `VOYAGE_API_KEY`. It does not set
`SEMANTIC_SEARCH_ENABLED`, which is `false` in the published image, so this is
keyword search too.

`wsl-docker.json` does the same and sets `DOCKER_HOST`. `auto-detect.json` runs
`mcp-index` directly in a container or without Docker, and the published image otherwise.

### Docker Sidecar Configuration

**File:** `.mcp.json.templates/docker-sidecar.json`

```json
{
  "mcpServers": {
    "code-index-sidecar": {
      "command": "docker",
      "args": [
        "exec",
        "-i",
        "mcp-sidecar",
        "mcp-index",
        "stdio"
      ],
      "env": {
        "MCP_WORKSPACE_ROOT": "/workspace",
        "VOYAGE_API_KEY": "${VOYAGE_API_KEY:-}",
        "MCP_LOG_LEVEL": "${MCP_LOG_LEVEL:-INFO}"
      }
    }
  }
}
```

It connects to the container from
`docker/compose/development/docker-compose.mcp-sidecar.yml`. That container cannot
build or search an index as it is; see the
[Docker guide](DOCKER_GUIDE.md#option-2-docker-sidecar-pattern). In a dev container,
use the native configuration.

## Manual Configuration

### Basic Structure

Every `.mcp.json` file follows this structure:

```json
{
  "mcpServers": {
    "server-name": {
      "command": "executable",
      "args": ["arg1", "arg2"],
      "cwd": "working-directory",
      "env": {
        "KEY": "value"
      }
    }
  }
}
```

### Common Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `${workspace}` | Your project folder. Claude Code does not set it: run `export workspace="$PWD"` before you start the client, or write the path | None |
| `${HOME}` | User's home directory | System home |
| `${VARIABLE:-default}` | Environment variable with default | `default` if not set |

### Environment Variables

More variables are in the
[environment variables reference](configuration/ENVIRONMENT-VARIABLES.md).
`MCP_LOG_LEVEL`, which the templates set, has no effect at present.

#### Core Settings

| Variable | Description | Values |
|----------|-------------|--------|
| `MCP_WORKSPACE_ROOT` | Repository used when a tool call names none | Path (default: the server's working directory) |
| `MCP_ALLOWED_ROOTS` | Directories that clients may name and answers may show; see [the path guard](security/path-guard.md) | Paths separated by `:`, or `;` on Windows. If unset, answers are not limited, and tools accept paths inside `MCP_WORKSPACE_ROOT`, else the working directory |
| `MCP_MAX_FILE_SIZE_BYTES` | Max file size to index | Bytes (default: 10485760) |

#### Feature Flags

| Variable | Description | Default |
|----------|-------------|---------|
| `SEMANTIC_SEARCH_ENABLED` | Enable AI-powered search | true (false in the published image) |

#### API Keys

| Variable | Description | Required For |
|----------|-------------|--------------|
| `VOYAGE_API_KEY` | Voyage AI API key | Semantic search with Voyage AI; see [Enable Semantic Search](../README.md#-enable-semantic-search) |
| `GITHUB_TOKEN` | GitHub access token | Artifact commands, if the GitHub CLI (`gh`) is not signed in |

## Advanced Configurations

### Multi-Repository Setup

For one shared server, allow the unrelated repository roots, register one worktree
per git common directory, and check readiness before MCP tool use:

```json
{
  "mcpServers": {
    "code-index": {
      "command": "mcp-index",
      "args": ["stdio"],
      "env": {
        "MCP_ALLOWED_ROOTS": "/home/me/projects/repo-a:/home/me/projects/repo-b",
        "SEMANTIC_SEARCH_ENABLED": "false"
      }
    }
  }
}
```

Set `SEMANTIC_SEARCH_ENABLED` to `true` if a semantic provider is configured.

Then register and index each one:

```bash
cd /home/me/projects/repo-a
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository register .
mcp-index repository sync

# Repeat for the other repositories, then check readiness
mcp-index repository list -v
```

Same-repo sibling worktrees and non-default branch queries are unsupported in
v3 indexed routing. They return `index_unavailable` with
`safe_fallback: "native_search"` and readiness remediation. A second server
instance does not change this. Use native search in those checkouts.

### Custom Docker Images

The `docker run` examples from here on show one option each. A working setup also
needs the [settings the launcher uses](DOCKER_GUIDE.md#docker-run-settings).

Use locally built or custom images:

```json
{
  "mcpServers": {
    "code-index-custom": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "${workspace}:/workspace",
        "registry.example.com/code-index-mcp:custom",
        "mcp-index", "stdio"
      ]
    }
  }
}
```

### Resource Limits

Add Docker resource constraints:

```json
{
  "mcpServers": {
    "code-index-limited": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "--memory", "2g",
        "--cpus", "2",
        "-v", "${workspace}:/workspace",
        "ghcr.io/consiliency/code-index-mcp@sha256:<published-digest>",
        "mcp-index", "stdio"
      ]
    }
  }
}
```

### Network Isolation

Without network access, semantic search does not work:

```json
{
  "mcpServers": {
    "code-index-isolated": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "--network", "none",
        "-v", "${workspace}:/workspace",
        "ghcr.io/consiliency/code-index-mcp@sha256:<published-digest>",
        "mcp-index", "stdio"
      ]
    }
  }
}
```

## Troubleshooting

### Common Issues

#### 1. Docker Command Not Found

**Symptoms:**
```
Error: command 'docker' not found
```

**Solutions:**
- Install Docker Desktop (Windows/Mac)
- Install Docker Engine (Linux)
- Use native Python configuration instead

#### 2. Permission Denied

**Symptoms:**
```
docker: permission denied while trying to connect to the Docker daemon
```

**Solutions:**
- Add user to docker group: `sudo usermod -aG docker $USER`
- Restart terminal/system
- Use `sudo` (not recommended)

#### 3. Volume Mount Issues

**Symptoms:**
```
Error: invalid mount config for type "bind"
```

**Solutions:**
- Check path exists
- Use absolute paths
- On Windows, ensure drive is shared in Docker Desktop

#### 4. MCP Connection Timeout

**Symptoms:**
```
MCP server did not respond within timeout
```

**Solutions:**
- Increase Claude Code timeout settings
- Check Docker is running
- Verify image is downloaded
- Check system resources

### Debug Mode

Log the first 200 characters of tool responses, which can include source code, to
stderr with `MCP_DEBUG=1`:

```json
{
  "mcpServers": {
    "code-index-debug": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "${workspace}:/workspace",
        "-e", "MCP_DEBUG=1",
        "ghcr.io/consiliency/code-index-mcp@sha256:<published-digest>",
        "mcp-index", "stdio"
      ]
    }
  }
}
```

### Testing Configuration

Test your configuration:

```bash
# The image and CLI start
docker run --rm "${MCP_DOCKER_IMAGE:-ghcr.io/consiliency/code-index-mcp@sha256:<published-digest>}" mcp-index --version
```

## Security Considerations

### Best Practices

1. **Keep the workspace writable**: the index is written to `.mcp-index/` in it.

2. **Disable Network** for offline usage:
   ```json
   "--network", "none"
   ```

3. **Limit Resources** to prevent DoS:
   ```json
   "--memory", "2g",
   "--cpus", "2"
   ```

4. **Use Non-Root User** (built into our images):
   ```dockerfile
   USER mcp
   ```

5. **Validate Environment Variables**:
   - Never hardcode API keys
   - Use `${VAR:-}` syntax for optional vars
   - Validate paths before mounting

### Sensitive Data

The system automatically filters sensitive files:

**Excluded by default:**
- `.env*` files
- `*.key`, `*.pem`, `*.p12` files
- Names that contain `secret` or `password`, source files included
- `.git` directory contents
- Files matching `.gitignore`
- Files matching `.mcp-index-ignore`

Add your own patterns to `.mcp-index-ignore`. A `!` pattern there can take a built-in
exclusion back.
`mcp-index repository register <path> --no-artifacts` leaves a repository out of
automatic and workspace publishing. `mcp-index artifact push` still works for it.

## Next Steps

1. **Quick Start**: Run `./scripts/setup-mcp-json.sh` for automatic setup
2. **Customize**: Copy and modify templates as needed
3. **Test**: Use debug mode to verify configuration
4. **Optimize**: Adjust resource limits and features
5. **Secure**: Follow security best practices

For more information:
- [Docker Guide](DOCKER_GUIDE.md) - Docker-specific setup
- [README](../README.md) - General documentation
- [Architecture](../architecture/README.md) - System design
