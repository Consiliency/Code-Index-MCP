# Docker Guide for MCP Index Server

This guide documents the published stable-surface Docker path for Code-Index-MCP `1.6.0`.
The documented container naming surface is `ghcr.io/consiliency/code-index-mcp`.
MCP STDIO is the primary LLM surface; FastAPI remains a secondary admin
surface. The historical pre-GA release checklist is
[validation/ga-readiness-checklist.md](validation/ga-readiness-checklist.md).
The Docker path is one explicit support surface in
[SUPPORT_MATRIX.md](SUPPORT_MATRIX.md); it does not widen the documented
language/runtime or topology contract. The container name is a separate surface
from the canonical Python distribution name `index-it-mcp`.

> **Published:** releases are pinned by digest in the release's
> `image-reference.txt` asset. The `v1.4.0` and `latest` image tags are not
> updated and point to an older release. For local development you can run
> `make release-smoke-container` and use the `local-smoke` tag; the installer
> offers it as a dev option and fails clearly if it has not been built.

Public alpha supports many unrelated repositories from one server when each repo
has one registered worktree per git common directory and the container
`MCP_ALLOWED_ROOTS` covers those mounts. Only the tracked/default branch is
indexed automatically. Indexed MCP results are authoritative only when readiness
is `ready`; unavailable indexes return `index_unavailable` with
`safe_fallback: "native_search"`.

## Table of Contents

1. [Overview](#overview)
2. [Image Contract](#image-contract)
3. [Installation](#installation)
4. [Configuration](#configuration)
5. [Usage](#usage)
6. [API Key Management](#api-key-management)
7. [GitHub Artifact Sync](#github-artifact-sync)
8. [MCP Integration](#mcp-integration)
9. [Nested Container Scenarios](#nested-container-scenarios)
10. [Troubleshooting](#troubleshooting)
11. [Advanced Topics](#advanced-topics)
12. [Support](#support)

## Overview

The MCP Index Server image provides a containerized solution for code indexing
without requiring local Python installation. Language support varies by plugin,
sandbox path, and optional dependencies; see [SUPPORT_MATRIX.md](SUPPORT_MATRIX.md)
for the canonical support contract.

### Why Docker?

- **Containerized setup**: Docker supplies the Python runtime and package install
- **Consistency**: Same environment for all users
- **Isolation**: No conflicts with system packages
- **Portability**: Runs on Linux, macOS, and Windows

## Image Contract

There is one image package:

```bash
# ghcr.io/consiliency/code-index-mcp@sha256:...
export MCP_IMAGE_REF=$(curl -fsSL https://github.com/Consiliency/Code-Index-MCP/releases/download/v1.6.0/image-reference.txt)
```

The image's default command starts the FastAPI admin gateway, so name the command
you want: `mcp-index stdio` for the MCP server.

Enable optional behavior with environment variables and installed extras rather
than relying on documented variant tags. Semantic search requires provider
configuration and is off by default in the image; artifact sync requires GitHub CLI
authentication and suitable repository permissions.

## Installation

### Quick Install (Linux/macOS)

Run the installer in your project. It installs a `mcp-index` launcher and writes
`.mcp.json` there, replacing an existing one.

```bash
curl -fsSLO https://raw.githubusercontent.com/Consiliency/Code-Index-MCP/main/scripts/install-mcp-docker.sh
bash install-mcp-docker.sh
```

### Quick Install (Windows PowerShell)

```powershell
iwr -useb https://raw.githubusercontent.com/Consiliency/Code-Index-MCP/main/scripts/install-mcp-docker.ps1 | iex
```

### Manual Installation

1. **Install Docker**:
   - Linux: `curl -fsSL https://get.docker.com | sh`
   - macOS: Download [Docker Desktop](https://www.docker.com/products/docker-desktop/)
   - Windows: Download [Docker Desktop](https://www.docker.com/products/docker-desktop/)

2. **Pull the image**:
   ```bash
   docker pull "$MCP_IMAGE_REF"
   ```

3. Run it with the settings the launcher uses; see
   [Docker Run Settings](#docker-run-settings).

## Configuration

### Environment Variables

The container does not read `.env` from the workspace. The launcher sets the
workspace, registry and environment, and passes on `VOYAGE_API_KEY`. To pass
anything else, add `-e NAME` to the `docker run` lines in the launcher:
`/usr/local/bin/mcp-index`, or on Windows
`%USERPROFILE%\AppData\Local\Microsoft\WindowsApps\mcp-index.bat`.

The launcher runs keyword search only. For semantic search, use a native install
and see [Enable Semantic Search](../README.md#-enable-semantic-search).

## Usage

### Basic Commands

With the launcher from Quick Install:

```bash
# Register the current directory, then build its index
mcp-index setup
mcp-index repository sync

# Start the MCP server
mcp-index

# Show version
mcp-index --version

# Pull the pinned image again; rerun the installer to change release
mcp-index upgrade
```

### Docker Run Settings

A plain `docker run ... mcp-index stdio` starts a server with an empty repository
registry, so searches return `index_unavailable`. The launcher adds what is
needed:

| Setting | Why |
|---|---|
| Workspace mounted at `/workspace`, with `--workdir /workspace` | The repository to index |
| A registry folder mounted at `/app/.mcp`, `HOME=/app/.mcp` and `MCP_REPO_REGISTRY` | Keeps the registration between runs |
| `MCP_ENVIRONMENT=development` | The image defaults to `production`, where `repository sync` requires `DATABASE_URL`, `JWT_SECRET_KEY`, `DEFAULT_ADMIN_EMAIL` and `REDIS_URL` |
| `--user "$(id -u):$(id -g)"` (Linux and macOS) | Lets the container write the index as you |
| `MCP_WORKSPACE_ROOT` and `MCP_ALLOWED_ROOTS` set to `/workspace` | Allows access to the mount |
| The Git common directory mounted read-only at `/mcp-git`, and `MCP_GIT_COMMON_DIR=/mcp-git` | Identifies the repository. For a linked worktree, the launcher also mounts a `.git` file that points there |

Because the launcher sets `MCP_ALLOWED_ROOTS`, a text search always reads at least its
first 1000 hits. It is slower than without the variable, and lower-ranked files of a fuzzy
search can differ. See [the path guard](security/path-guard.md).

The launcher serves one repository. To serve many unrelated repositories from one
server, use a native install, set `MCP_ALLOWED_ROOTS`, register each repo, and
inspect readiness before MCP tool use.

Register one worktree per git common directory. Same-repo sibling worktrees and
non-default branch queries return `index_unavailable` with
`safe_fallback: "native_search"` instead of reusing another checkout's index.

## API Key Management

### Voyage AI Setup

Only semantic search in a native install uses this key; the launcher runs keyword
search. The key alone does not select Voyage AI: follow
[Enable Semantic Search](../README.md#-enable-semantic-search).

1. **Get an API Key**:
   - Visit https://www.voyageai.com/
   - Sign up for free account
   - Generate API key in dashboard

2. **Configure the Key**:
   ```bash
   export VOYAGE_API_KEY=your-key
   ```

## GitHub Artifact Sync

No index is uploaded to GitHub unless you push an artifact. Semantic search sends
source code to the providers you configure. Downloading and publishing need the
GitHub CLI (`gh`), signed in; the image does not contain it. Use a native install on
the host. It has its own registry, so register the repository there first; a push
also needs a synced index. Call it as `index-it-mcp`, the same CLI, because the
launcher is also named `mcp-index`:

```bash
# Check local artifact state
index-it-mcp artifact workspace-status

# Download the latest index
index-it-mcp artifact pull --latest --repository <name>

# Prepare your index for publishing
index-it-mcp artifact push --repository <name> --prepare-only
```

To publish it, follow
[Publication and Signing](guides/artifact-persistence.md#publication-and-signing).

### Security Features

- Automatic .gitignore filtering
- Additional patterns via .mcp-index-ignore
- Prints how many files were included and excluded
- Filename filtering only; it is not a secret scanner

## MCP Integration

### Claude Code Configuration

The installer writes this `.mcp.json`, which starts the launcher:

```json
{
  "mcpServers": {
    "code-index": {
      "command": "mcp-index",
      "args": ["stdio"]
    }
  }
}
```

On Windows it writes `"command": "cmd.exe"` with
`"args": ["/c", "mcp-index", "stdio"]`; restart the terminal after the install.

Register the repository first, with `mcp-index setup` and
`mcp-index repository sync`.

## Nested Container Scenarios

### Overview

Nested container scenarios occur when you're already running inside a container (like a VS Code dev container) and need to run MCP Docker images. This is common in modern development workflows.

### Common Scenarios

1. **VS Code Dev Containers** in WSL2 with Docker Desktop
2. **GitHub Codespaces** or similar cloud environments
3. **CI/CD pipelines** running in containers
4. **Docker-in-Docker** development environments

### Solutions

#### Option 1: Native Python (Recommended for Dev Containers)

If you're already in a development container with `index-it-mcp` installed, use this
`.mcp.json`:

```json
{
  "mcpServers": {
    "code-index-native": {
      "command": "mcp-index",
      "args": ["stdio"]
    }
  }
}
```

Register the repository first, with `mcp-index repository register .` and
`mcp-index repository sync`.

**Advantages:**
- No nested Docker complexity
- Direct file access
- Faster startup
- No permission issues

#### Option 2: Docker Sidecar Pattern

The Compose file `docker/compose/development/docker-compose.mcp-sidecar.yml` starts
the published image next to your dev container, but the sidecar cannot build or
search an index as it is. It has no registered repository, and the image runs in
production mode without the [settings that mode needs](#docker-run-settings). Use
Option 1 instead. For the ports and passwords of the other Compose files, see
[Docker Support](../docker/README.md#ports-and-passwords).

#### Option 3: Docker Socket Mounting

Share the Docker socket with your dev container:

```yaml
# .devcontainer/docker-compose.yml
version: '3.8'
services:
  devcontainer:
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - .:/workspace
```

Then use standard Docker commands inside the container. `-v` paths name folders on
the Docker host, so the launcher works only if the project has the same path there.

**⚠️ Security Warning:** Mounting Docker socket grants root-equivalent access.

#### Option 4: Remote Docker Context

Connect to Docker running on the host:

```bash
# Inside dev container
export DOCKER_HOST=tcp://host.docker.internal:2375
docker version
```

`-v` paths name folders on the host here too.

**⚠️ Security Warning:** Port 2375 is an unauthenticated Docker daemon. Anyone who
can reach it has root-equivalent access to the host.

### WSL2 Specific Configuration

For WSL2 with Docker Desktop:

1. **Ensure WSL integration is enabled** in Docker Desktop settings
2. **Run the launcher from the WSL path** of your project, for example
   `/mnt/c/Users/name/project`. The `.mcp.json` from
   [Claude Code Configuration](#claude-code-configuration) works unchanged.

### Automatic Configuration

In a clone of this repository, the setup script picks a template for `.mcp.json` and
backs up an existing file. Its Docker templates have no registered repository; for
Docker, use [Quick Install](#quick-install-linuxmacos) instead. The templates use
`${workspace}`, which Claude Code does not set: run `export workspace="$PWD"` before
you start it.

```bash
./scripts/setup-mcp-json.sh

# Output in a dev container includes:
# [INFO] Detected environment: devcontainer
# [INFO] Using native Python execution (already in container)
# [SUCCESS] Created .mcp.json for devcontainer environment
```

### Best Practices

1. **Check environment first:**
   ```bash
   # Are we in a container?
   if [ -f /.dockerenv ]; then
     echo "Running in container"
   fi
   ```

2. **Use appropriate configuration:**
   - Dev containers → Native Python
   - CI/CD → Docker-in-Docker

3. **Avoid recursive containers:**
   - Don't run Docker inside Docker inside Docker
   - Use native Python instead

4. **Handle permissions carefully:**
   - Match UID/GID between containers
   - Use named volumes for persistent data

### Debugging Nested Containers

```bash
# Check Docker availability
docker version

# Check that the image and CLI start
docker run --rm "$MCP_IMAGE_REF" mcp-index --version

# Verify volume mounts
docker run --rm -v $(pwd):/workspace alpine ls -la /workspace

# Check container logs
docker logs <container>
```

## Troubleshooting

### Common Issues

#### 1. Docker not found
```bash
Error: Docker command not found
Solution: Install Docker Desktop or Docker Engine
```

#### 2. Permission denied
```bash
Error: docker: permission denied
Solution: Add user to docker group: sudo usermod -aG docker $USER
```

#### 3. No semantic results
The launcher runs keyword search only, with or without `VOYAGE_API_KEY`. See
[Environment Variables](#environment-variables).

#### 4. Out of memory
```bash
Error: Container killed (OOM)
Solution: Increase Docker memory limit in Docker Desktop settings
```

### Health Checks

```bash
# Check that the image and CLI start
docker run --rm "$MCP_IMAGE_REF" mcp-index --version

# With the Quick Install launcher: check repository readiness
mcp-index repository list -v
```

## Advanced Topics

### Custom Dockerfile

Extend the published image for your needs:

```dockerfile
# Pass --build-arg MCP_IMAGE_REF="$MCP_IMAGE_REF"
ARG MCP_IMAGE_REF
FROM ${MCP_IMAGE_REF}

COPY my-profiles.yaml /app/my-profiles.yaml
ENV MCP_PROFILES_PATH=/app/my-profiles.yaml
```

### Volume Mounts

The launcher writes the index to `.mcp-index/` and the registry to
`.mcp-index/docker-registry/` in the workspace, so both persist between runs. The
workspace mount must be writable.

## Support

- **Documentation**: https://github.com/Consiliency/Code-Index-MCP/tree/main/docs
- **Issues**: https://github.com/Consiliency/Code-Index-MCP/issues
