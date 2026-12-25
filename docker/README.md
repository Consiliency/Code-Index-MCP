# Docker Support for MCP Index Server

This directory contains Docker configurations for the MCP Index Server, providing containerized deployment options for different use cases.

## Directory Structure

```
docker/
├── dockerfiles/           # Dockerfile variants
│   ├── Dockerfile.minimal # Zero-configuration version
│   ├── Dockerfile.standard # Semantic search enabled
│   └── Dockerfile.full    # Complete production stack
├── compose/              # Docker Compose files
│   ├── development/      # Dev environment configs
│   └── production/       # Production configs
└── config/               # Configuration templates
```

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

The Compose files build from Dockerfiles in the repository root, and those now
live in `docker/dockerfiles/`. They do not build as they are.
`docker-compose.qdrant.yml` works on its own and starts a local Qdrant once
`QDRANT_API_KEY` is set.

## Services Overview

### Core Services

| Service | Port | Description | Health Check |
|---------|------|-------------|--------------|
| mcp-server | 8000 | Main MCP Server API | `/health` |
| redis | 6379 | Cache and session storage | `redis-cli ping` |
| qdrant | 6333, 6334 (loopback) | Vector database for semantic search; requires `QDRANT_API_KEY` (see `docs/operations/qdrant-authentication.md`) | `/readyz` |

### Monitoring Services (Optional)

| Service | Port | Description | Profile |
|---------|------|-------------|---------|
| prometheus | 9090 | Metrics collection | `monitoring` |
| grafana | 3000 | Metrics visualization | `monitoring` |
| redis-commander | 8081 | Redis GUI | `debug` |

## Dormant Features Activation

### 1. Semantic Search
Requires Voyage AI API key and Qdrant:

```bash
# Set environment variables
export VOYAGE_API_KEY="your-key"
export SEMANTIC_SEARCH_ENABLED=true

# Or add to .env file
echo "VOYAGE_API_KEY=your-key" >> .env
echo "SEMANTIC_SEARCH_ENABLED=true" >> .env

# Restart services
docker-compose restart mcp-server
```

### 2. Redis Caching
Enabled by default in docker-compose:

```bash
# Verify Redis is working
docker-compose exec redis redis-cli ping
# Should return: PONG

# Check cache stats
curl http://localhost:8000/cache/stats
```

## Environment Configuration

```bash
cp .env.example .env
# Edit .env for development settings
```

## Data Persistence

### Volumes
- `redis-data`: Redis cache and session data
- `qdrant-data`: Vector embeddings and collections
- `prometheus-data`: Metrics historical data
- `grafana-data`: Dashboard configurations
- `./data`: SQLite database and application data

### Backup
```bash
# Backup all data
docker run --rm -v mcp_redis-data:/data -v $(pwd)/backup:/backup alpine \
  tar czf /backup/redis-$(date +%Y%m%d).tar.gz -C /data .

docker run --rm -v mcp_qdrant-data:/data -v $(pwd)/backup:/backup alpine \
  tar czf /backup/qdrant-$(date +%Y%m%d).tar.gz -C /data .

# Backup SQLite database
cp ./data/code_index.db ./backup/code_index-$(date +%Y%m%d).db
```

## Troubleshooting

### Common Issues

#### 1. Semantic Search Not Working
```bash
# Check Voyage AI API key
docker-compose exec mcp-server env | grep VOYAGE_API_KEY

# Check Qdrant connection
docker-compose exec mcp-server curl -f http://qdrant:6333/readyz

# Check logs
docker-compose logs mcp-server | grep -i semantic
```

#### 2. Redis Connection Issues
```bash
# Check Redis health
docker-compose exec redis redis-cli ping

# Check connection from app
docker-compose exec mcp-server redis-cli -h redis ping

# Check Redis logs
docker-compose logs redis
```

#### 3. Memory Issues
```bash
# Check container memory usage
docker stats

# Adjust memory limits in docker-compose.yml
# Add to service definition:
deploy:
  resources:
    limits:
      memory: 2G
```

#### 4. Performance Issues
```bash
# Check all service health
docker-compose ps

# Monitor resource usage
docker stats --no-stream

# Check application metrics
curl http://localhost:8000/metrics/json
```

### Logs and Debugging

```bash
# View all logs
docker-compose logs -f

# View specific service logs
docker-compose logs -f mcp-server
docker-compose logs -f redis
docker-compose logs -f qdrant

# Enter container for debugging
docker-compose exec mcp-server bash
docker-compose exec redis redis-cli
```

## Production Deployment

### 1. Security Considerations
- Change all default passwords
- Use strong JWT secrets
- Configure proper CORS origins
- Use SSL/TLS certificates
- Set up firewall rules
- Use managed services for Redis/Qdrant when possible

### 2. Scaling Considerations
- Use Redis cluster for high availability
- Use Qdrant Cloud for managed vector database
- Configure proper resource limits
- Set up load balancing
- Monitor memory and CPU usage

### 3. Monitoring Setup
- Configure Prometheus for metrics collection
- Set up Grafana dashboards
- Configure alerting rules
- Monitor service health endpoints
- Set up log aggregation

For more detailed deployment instructions, see the [Deployment Guide](../docs/DEPLOYMENT-GUIDE.md).
