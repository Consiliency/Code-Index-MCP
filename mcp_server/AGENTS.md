# MCP Server Agent Configuration

This file defines the capabilities and constraints for AI agents working with the MCP server core implementation.

## Current Implementation Status

Beta. `../docs/SUPPORT_MATRIX.md` states the support tier of each surface and language.

### What is implemented
- **STDIO MCP server** (`cli/stdio_runner.py`): the primary surface. Tools: `symbol_lookup`, `search_code`, `get_status`, `list_plugins`, `reindex`, `write_summaries`, `summarize_sample`, `handshake`
- **FastAPI gateway** (`gateway.py`): secondary, for admin and diagnostics. Main endpoints: `/symbol`, `/search`, `/status`, `/plugins`, `/reindex`
- **Dispatcher** (`dispatcher/`): plugin routing by file extension, indexing, search and symbol lookup
- **Specialized plugins** (`plugins/`): Python, C, C++, JavaScript, TypeScript, Dart, HTML/CSS, Java (needs the `java` extra), Go, Rust, C#, Swift, Kotlin, Markdown
- **Storage** (`storage/`): SQLite with FTS5; Qdrant holds the vectors for semantic search
- **File watcher** (`watcher/`, `watcher_multi_repo.py`): syncs the index of a registered repository to its commits; uncommitted edits are not indexed
- **Semantic search** (optional): Voyage AI or an OpenAI-compatible endpoint. While it is not ready, a semantic query is refused, not answered from text search
- **Security** (`security/`): JWT login, roles and rate limiting for the gateway
- **Health and metrics**: `/health`, `/ready`, `/liveness`; Prometheus metrics (`metrics/`) need the `semantic` or `production` extra
- **Cache** (`cache/`): query results of the gateway

### Language Plugins Overview
The language plugins are in `plugins/`.
The current support contract is documented in `../docs/SUPPORT_MATRIX.md`;
do not treat every registry language as equivalent under default sandbox mode.
Plugins run in a sandbox unless `MCP_PLUGIN_SANDBOX_DISABLE=1` is set. Languages
without a sandbox module, such as plain text, have no plugin in the default mode.

## ESSENTIAL_COMMANDS

```bash
# MCP server (primary)
uv run mcp-index stdio

# Admin gateway on http://127.0.0.1:8765
# Needs JWT_SECRET_KEY (32 characters or more) and DEFAULT_ADMIN_PASSWORD (8 or more,
# with three of upper case, lower case, digit, symbol)
uv run mcp-index serve --reload

# Testing Implementation (needs the dev extra, see DEVELOPMENT_ENVIRONMENT)
# --no-cov: the 35% coverage floor in pytest.ini is for the whole suite
uv run pytest tests/test_gateway.py -v --no-cov
uv run pytest tests/test_dispatcher.py -v --no-cov
uv run pytest tests/test_python_plugin.py -v --no-cov

# API Testing
# TOKEN is the access_token from POST /api/v1/auth/login
# (JSON body: username "admin", password DEFAULT_ADMIN_PASSWORD)
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/status
curl -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8765/symbol?symbol=parse"
curl -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8765/search?q=def%20parse&limit=10"

# Debugging
uv run mcp-index stdio 2>stderr.log  # Server logs go to stderr
tail -f "$MCP_LOG_FILE"  # Only if MCP_LOG_FILE is set
```

## CODE_STYLE_PREFERENCES

```python
# Plugin interface (plugin_base.py), signatures only
class Plugin(IPlugin):
    lang = "python"
    def supports(self, path: str | Path) -> bool: ...
    def indexFile(self, path: str | Path, content: str) -> IndexShard: ...
    def getDefinition(self, symbol: str) -> SymbolDef | None: ...
    def findReferences(self, symbol: str) -> Iterable[Reference]: ...
    def search(self, query: str, opts: SearchOpts | None = None) -> Iterable[SearchResult]: ...

# Gateway: /symbol and /search return the result itself; errors raise HTTPException

# Type Hints Required
```

## ARCHITECTURAL_PATTERNS

```python
# MCP Server Architecture Components
cli/               # mcp-index commands and the STDIO server
gateway.py         # FastAPI endpoints
dispatcher/        # Plugin routing, indexing, search and lookup
plugin_base.py     # IPlugin, the interface of all plugins
plugins/           # Language plugins, plugin_factory.py, language_registry.py
plugin_system/     # Plugin discovery and management
sandbox/           # Worker processes for sandboxed plugins
storage/           # SQLite persistence layer
indexer/           # BM25 and hybrid search, reranking
watcher/           # File watcher and Git ref poller
health/            # Repository readiness
security/          # Gateway login and rate limiting, allowed paths
artifacts/         # Publishing and downloading index artifacts
utils/             # TreeSitter wrapper, indexing utilities

# Plugin Discovery Pattern
# plugins/plugin_factory.py creates the plugin of a language
# plugins/language_registry.py maps file extensions to languages

# Caching Pattern
# cache/query_cache.py caches query results of the gateway
```

## NAMING_CONVENTIONS

```python
# Files: snake_case.py
gateway.py, plugin_factory.py, plugin_base.py
sqlite_store.py, file_watcher.py

# Classes: PascalCase
class FileWatcher, class PluginFactory, class AuthManager

# Functions: snake_case
def cache_symbol_lookup(), def setup_logging()
# The IPlugin methods are camelCase: indexFile, getDefinition, findReferences

# Plugin Structure
mcp_server/plugins/{language}_plugin/
├── __init__.py
├── plugin.py          # Main plugin implementation
└── AGENTS.md          # Plugin-specific guidance (some plugins)
```

## DEVELOPMENT_ENVIRONMENT

```bash
# Python 3.14 or later; uv creates .venv
uv sync --locked --extra dev
uv run mcp-index --version

# FastAPI Development
# --reload restarts the gateway when a source file changes
# API docs available at: http://127.0.0.1:8765/docs

# Testing Environment
uv run pytest --version
# Use fixtures from tests/conftest.py
# Test isolation with temporary directories

# Plugin Development
# Follow python_plugin as reference implementation
# tree-sitter-language-pack downloads grammars on first use;
# `mcp-index grammars prefetch` gets them ahead of time
```

## TEAM_SHARED_PRACTICES

```python
# Implementation Status: Always update AGENTS.md with actual status
# Plugin Development: Use python_plugin as template
# API Development: Follow FastAPI response patterns
# Error Handling: Structured error responses required
# Testing: Integration tests for all plugins

# Plugin Interface Compliance:
# - All methods must be implemented (no pass/...)
# - Use Tree-sitter for parsing when possible
# - Return structured data formats
# - Handle errors gracefully

# Performance Considerations:
# - Use async/await for I/O operations
# - Lazy loading for large codebases
# - Monitor memory usage during indexing
```
