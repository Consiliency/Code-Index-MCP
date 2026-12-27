# Docker Support for MCP Index Server

This directory holds the Dockerfile of the published image, and older Dockerfiles and
Compose files. To use the server with Docker, follow the Quick Start.

## Directory Structure

```
docker/
├── dockerfiles/           # Dockerfile.production builds the published image
└── compose/
    ├── development/
    └── production/
```

`Dockerfile.standard` and `Dockerfile.full` copy files that are not in the repository,
so they do not build.

## Quick Start

### Using Pre-built Images

> **Published:** releases are pinned by digest in the release's
> `image-reference.txt` asset; version and `latest` tags are not updated. For
> local development you can also build the image with
> `make release-smoke-container` and use the `local-smoke` tag — see
> `docs/DOCKER_GUIDE.md`.

```bash
# Installs a `mcp-index` launcher for ghcr.io/consiliency/code-index-mcp, pinned by digest.
# Run it in your project: it also writes .mcp.json there, replacing an existing one.
curl -fsSLO https://raw.githubusercontent.com/Consiliency/Code-Index-MCP/main/scripts/install-mcp-docker.sh
bash install-mcp-docker.sh

mcp-index setup            # register the current directory
mcp-index repository sync  # build its index
mcp-index stdio            # start the MCP server
```

### Release Smoke

```bash
make release-smoke
make release-smoke-container
```

### Compose Files

Only `docker-compose.qdrant.yml` in the repository root works as it is. It starts a
local Qdrant on ports 6333 and 6334 (loopback only) once `QDRANT_API_KEY` is set; see
[Qdrant authentication](../docs/operations/qdrant-authentication.md).

The other Compose files do not give a working setup:

- Most build from Dockerfiles that are not where they look; those files are in
  `docker/dockerfiles/`.
- `docker-compose.mcp-sidecar.yml` starts the published image without a registered
  repository, so it cannot search.
- `docker-compose.monitoring.yml` mounts configuration files that are not there.
- `docker-compose.production.yml` also needs an `.env.production` beside it.

### Ports and Passwords

The Compose files publish their ports on `127.0.0.1` only, except 80, 443 and 8000 in
`docker-compose.production.yml`, which are public. To reach another port from a
different machine, use an SSH tunnel, or replace the list in an override file:

```yaml
services:
  grafana:
    ports: !override
      - "3000:3000"
```

Without `!override`, Compose adds the list to the original one, and the same port
cannot be bound twice. Set up a login on the service before you open its port.

`docker-compose.production.yml` and `docker-compose.monitoring.yml` need
`GRAFANA_ADMIN_PASSWORD`, in the environment or in the file given with `--env-file`.
Compose reads it for every command, so `down`, `ps` and `logs` may ask for it too. A Grafana
volume that already exists keeps its old password: change it in Grafana.

For more detailed deployment instructions, see the [Deployment Guide](../docs/DEPLOYMENT-GUIDE.md).
