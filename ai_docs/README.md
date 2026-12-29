# AI Documentation Index

Background notes on third-party tools, written in mid 2025. They are not documentation of this project: the code examples are generic, and some tools described here are not used. For the project itself start at [README.md](../README.md).

## Core Frameworks

### [FastAPI](./fastapi_overview.md)
Web framework of the secondary admin HTTP gateway (`mcp-index serve`). MCP clients use STDIO (`mcp-index stdio`).

### [Pydantic](./pydantic_overview.md)
Data validation using Python type annotations. Used for request/response models, configuration management, and schema generation.

### [MCP](./MCP.md)
Copy of modelcontextprotocol.io from mid 2025. The current text is at https://modelcontextprotocol.io.

### [Tree-sitter](./tree_sitter_overview.md)
Incremental parsing library for code analysis. Provides language-agnostic parsing with error recovery for 100+ programming languages.

## Code Analysis Tools

### [Jedi](./jedi.md)
Static analysis library for Python. Provides code completion, goto definitions, reference finding, and type inference.

### [Voyage AI](./voyage_ai_overview.md)
State-of-the-art embedding models for semantic code understanding. Powers semantic search and code similarity features.

## Storage & Search

### [SQLite FTS5](./sqlite_fts5_overview.md)
Full-text search extension for SQLite. Provides efficient code search with support for boolean queries and ranking.

### [Qdrant](./qdrant.md)
Vector database for semantic search. Stores and queries code embeddings for intelligent code discovery.

### [Redis](./redis.md)
In-memory data store. Optional backend of the gateway's query cache (`CACHE_BACKEND=redis` or `hybrid`; the default is `memory`).

### [Memgraph](./memgraph_overview.md)
Graph database. Not used by this project.

## Async & Background Processing

### [Celery](./celery_overview.md)
Distributed task queue for Python. Not used by this project.

### [Watchdog](./watchdog.md)
File system event monitoring. Prompts the server to index new commits of a registered repository.

## Cloud & Communication

### [gRPC](./grpc_overview.md)
High-performance RPC framework. Not used by this project.

## Security & Monitoring

### [JWT Authentication](./jwt_authentication_overview.md)
JSON Web Tokens. The admin HTTP gateway uses them; the STDIO server does not.

### [Prometheus](./prometheus_overview.md)
Metrics collection. The admin HTTP gateway serves metrics at `/metrics`; a token is needed.

## Development Tools

- [Black and isort](./black_isort_overview.md)
- [Docker](./docker_overview.md)
- [GitHub Actions](./github_actions_overview.md)
- [mypy](./mypy_overview.md)
- [PlantUML](./plantuml_reference.md)
- [pytest](./pytest_overview.md)

## Quick Reference

| Technology | Purpose | Key Features |
|------------|---------|--------------|
| FastAPI | Admin HTTP gateway | Async, auto-validation, OpenAPI |
| Tree-sitter | Code Parsing | Incremental, error-tolerant, multi-language |
| SQLite FTS5 | Full-text Search | Fast queries, boolean operators, ranking |
| Redis | Optional query cache | In-memory, data structures |
| Qdrant | Vector Search | Semantic search, filtering, clustering |
| Jedi | Python Analysis | Completions, definitions, references |
| Watchdog | File Monitoring | Cross-platform, event-based, filters |
| JWT | Gateway authentication | Stateless, role-based |
| Prometheus | Monitoring | Time-series, alerting, visualization |

## Resources

- [MCP Server Architecture](../architecture/)
- [Development Roadmap](../ROADMAP.md)
- [Security Model](../architecture/security_model.md)
- [Performance Requirements](../architecture/performance_requirements.md)
