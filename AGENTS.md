# MCP Server Agent Configuration

This file defines the capabilities and constraints for AI agents working with this codebase.

## Current State

**System Complexity**: 5/5 (High — SQLite FTS5 + Qdrant vector index, 47 registered languages (15 with a plugin that the default sandbox supports), rerankers, query-intent routing)
**MCP Status**: Use MCP indexed search when repository readiness is `ready`; STDIO is the primary surface
**Support matrix**: Customer-facing language/runtime support claims live in `docs/SUPPORT_MATRIX.md`.
**Dependency truth**: Use `uv sync --locked`; `pyproject.toml` and `uv.lock` are canonical.

**Current verification boundary**: `docs/status/V14_EXECUTION.md` tracks
current work, `docs/status/V13_EXECUTION.md` the earlier hardening. Language registry inventory and earlier implementation summaries
are not installed-runtime, platform, or fleet acceptance. Keep the existing
support tiers in `docs/SUPPORT_MATRIX.md` and record untested combinations.

> **Beta status**: Multi-repo support and the STDIO interface are in beta. STDIO is the primary surface for LLM tool calls; FastAPI is a secondary admin surface for diagnostics and manual operations. Expect API surface changes before stable release.
>
> **Public alpha repository model**: v3 supports many unrelated repositories on
> one machine, with one registered worktree per git common directory. Only the
> tracked/default branch is indexed automatically. Indexed results are
> authoritative only when readiness is `ready`; unavailable indexes return
> `index_unavailable` with `safe_fallback: "native_search"`.

### What's Actually Implemented
- ✅ STDIO transport (`search_code`, `symbol_lookup`, `get_status`, `list_plugins`, `reindex`, `write_summaries`, `summarize_sample`, `handshake` MCP tools)
- ✅ FastAPI admin surface with endpoints: `/symbol`, `/search`, `/status`, `/plugins`, `/reindex`
- ✅ Dispatcher with caching and auto-initialization
- ✅ Python plugin fully functional with Tree-sitter + Jedi
- ✅ JavaScript/TypeScript plugin fully functional with Tree-sitter
- ✅ C plugin fully functional with Tree-sitter
- ✅ SQLite persistence layer with FTS5 search
- ✅ File watching starts in `_serve()` for registered repositories with auto-sync (`MultiRepositoryWatcher` and `RefPoller`) and stops in its `finally` block (EnhancedDispatcher mode only)
- ✅ Error handling and logging framework
- ✅ Comprehensive testing framework (pytest with fixtures)
- ✅ CI/CD pipeline with GitHub Actions
- ✅ Docker support and build system

### What's Recently Implemented
- ✅ C++ and HTML/CSS plugins with Tree-sitter; Dart plugin with regular expressions
- ✅ Advanced metrics collection with Prometheus
- ✅ Security layer with JWT authentication (FastAPI only; STDIO has the optional `handshake`)
- ✅ Comprehensive testing framework with parallel execution
- ✅ Docker and Kubernetes configurations (beta hardening in progress)
- ✅ Cache management and query optimization
- ✅ Real-world repository testing validation

## Agent Capabilities

### Code Understanding
- Parse and understand the intended architecture
- Navigate plugin structure
- Interpret C4 architecture diagrams

### Code Modification
- Add new language plugins
- Extend API endpoint definitions
- Update architecture diagrams
- Implement missing functionality

### Testing & Validation
- Run focused test files (for example `tests/test_python_plugin.py`)
- Validate TreeSitter functionality
- Check architecture consistency
- Identify implementation gaps

## MCP SEARCH STRATEGY (CRITICAL)

### Use Indexed Search When Readiness Is Ready
The codebase can use a pre-built index. Before treating
indexed results as authoritative, check `mcp__code-index-mcp__get_status()` for
repository readiness `ready` or honor the query tool response. If `search_code`
or `symbol_lookup` returns `code: "index_unavailable"` with
`safe_fallback: "native_search"`, use native `rg`/file tools and follow the
readiness remediation, usually `reindex`.

### Tool Priority Order:
1. **mcp__code-index-mcp__symbol_lookup** - For finding definitions when readiness is `ready`
   - Use for: Classes, functions, methods, variables
   - Returns: Exact location, signature, documentation
   - Speed target: <100ms
   - `result: "not_found"` from a ready index means no symbol match; `index_unavailable` means use `native_search`
   - Example: `mcp__code-index-mcp__symbol_lookup(symbol="PluginManager")`

2. **mcp__code-index-mcp__search_code** - For text/content search when readiness is `ready`
   - Use for: Text search, semantic queries
   - Supports: Literal terms (no regex; use `rg` for patterns), fuzzy=true for misspelled words, semantic search with semantic=true
   - Speed target: <500ms; returns ranked results with line numbers and `last_indexed` timestamp
   - `results: []` from a ready index means no code match; `index_unavailable` means use `native_search`
   - Example: `mcp__code-index-mcp__search_code(query="def process_file", limit=10)`
   - Semantic: `mcp__code-index-mcp__search_code(query="authentication flow", semantic=true)` (needs semantic readiness too; otherwise returns `semantic_not_ready`)

3. **Native tools (`rg`, file reads)** - Safe fallback for non-ready indexes
   - Use when MCP tools are unavailable or return `safe_fallback: "native_search"`
   - Use for reading specific files after indexed search identifies candidates
   - Use while `reindex` or other readiness remediation is pending

### Examples:
Check readiness first:
`mcp__code-index-mcp__get_status()`

When readiness is `ready`:
`mcp__code-index-mcp__search_code(query="class Plugin")`

When `index_unavailable` is returned:
use `rg` or file tools and follow the returned remediation.

### Additional MCP Tools:
- **mcp__code-index-mcp__get_status** - Check index health
- **mcp__code-index-mcp__list_plugins** - See language plugins and their availability
- **mcp__code-index-mcp__reindex** - Update index after changes
- **mcp__code-index-mcp__summarize_sample** - Summarize a few files to check quality
- **mcp__code-index-mcp__write_summaries** - Summarize chunks that have no summary (up to 500 per call by default)
- **mcp__code-index-mcp__handshake** - Authenticate when `MCP_CLIENT_SECRET` is set

### Custom Slash Commands Available:
- **/find-symbol** - Quick symbol lookup using MCP
- **/search-code** - Text search using MCP index
- **/mcp-tools** - Complete MCP tools reference

These commands are readiness-aware quick references and are available in `.claude/commands/`

## Agent Constraints

1. **Implementation Gaps**
   - Most core components are operational (SQLite, FTS5, dispatcher, file watcher, language plugins)

2. **Local-First Priority**
   - Design for local indexing
   - Maintain offline functionality goals
   - Minimize external dependencies

3. **Plugin Architecture**
   - Follow plugin base class requirements
   - Maintain language-specific conventions
   - Preserve plugin isolation design

4. **Security**
   - No hardcoded credentials
   - Respect file system permissions
   - Validate all external inputs

5. **Performance**
   - Consider indexing speed
   - Plan for efficient memory usage
   - Design efficient file watching

## Multi-Repo Operation

### Repo Identity

`compute_repo_id()` (`mcp_server/storage/repo_identity.py`) uses `git rev-parse --git-common-dir` (Tier 1) to derive a stable `repo_id`. All worktrees of the same repository share a single `repo_id`; switching branches does NOT change `repo_id`. Query tools classify sibling worktrees with the P27 unsupported-worktree readiness contract and return `index_unavailable` with `safe_fallback: "native_search"` instead of dispatching against the registered checkout's index. The result is stored in a `RepoContext` frozen dataclass (`mcp_server/core/repo_context.py`) that captures all per-repo runtime state.

### Default-Branch Policy

`RepositoryRegistry.register_repository()` (`mcp_server/storage/repository_registry.py`) infers the default branch from `origin/HEAD`, then local `main`, then `master`, then the current branch. Non-default branches are NOT indexed automatically — the server runs one `RefPoller` (`mcp_server/watcher/ref_poller.py`) beside `MultiRepositoryWatcher` (`mcp_server/watcher_multi_repo.py`). Every 30 seconds it checks each registered repo, and only its recorded default branch.

### MRREADY Rollout Gate

Treat repository and workspace status surfaces as rollout guidance, not query
results:

- `mcp-index repository list -v`, `mcp-index repository status`, and
  `mcp-index artifact workspace-status` surface rollout status values such as
  `ready`, `local_only`, `publish_failed`, `wrong_branch`,
  `partial_index_failure`, `stale_commit`, and `missing_index`.
- Query tools stay fail-closed and separate. Non-ready query paths still return
  `index_unavailable` with `safe_fallback: "native_search"`. One exception: while
  a live rebuild indexes a newer commit, results come from the previous index
  and carry `readiness.state: "stale_commit"`.
- The current operator verdict is `controlled rollout only` because multi-repo
  and STDIO remain beta even when a repository reports `ready`.

### Path Sandbox

Set `MCP_ALLOWED_ROOTS=/path/a:/path/b` using the OS path separator (`:` on Unix, `;` on Windows) to limit the paths that clients may name and the files that answers show. Tools `search_code`, `symbol_lookup`, `summarize_sample`, `write_summaries`, and `reindex` reject any path outside the allowlist with uniform error code `path_outside_allowed_roots`. A registered repository can still be selected by *name or ID*; `search_code`, `symbol_lookup` and `summarize_sample` then leave out its files outside the roots, but `reindex` and `write_summaries` work on it, and `write_summaries` sends its text to the summary provider. See `docs/security/path-guard.md`.

### Client Auth (Optional)

Set `MCP_CLIENT_SECRET=<shared-secret>` to require a `handshake` tool call before any other tool. `HandshakeGate` (`mcp_server/cli/handshake.py`) uses `hmac.compare_digest` for constant-time comparison. When `MCP_CLIENT_SECRET` is unset the server logs `running unauthenticated — MCP_CLIENT_SECRET not set` at startup.

### Security Hardening (P15)

Phase 15 introduced defense-in-depth hardening: plugin sandboxing (isolated worker processes with capability-based restrictions), artifact attestation (GitHub-signed digest of the artifact metadata, not SLSA provenance), metrics endpoint authentication (bearer token), path traversal guard validation (search, symbol and graph answers respect `MCP_ALLOWED_ROOTS`), and a `GITHUB_TOKEN` check at FastAPI gateway startup (a classic token needs `repo`). For details on operator knobs and threat model, see `docs/security/` (sandbox.md, attestation.md, path-guard.md, token-scopes.md). Agents should respect the documented security posture when operating this server — plugin sandboxing is always-on by default, and attestation mode defaults to `enforce`.

### Components

| Component | Path | Role |
|---|---|---|
| `RepoContext` | `mcp_server/core/repo_context.py` | Frozen per-repo runtime state |
| `StoreRegistry` | `mcp_server/storage/store_registry.py` | Thread-safe per-repo SQLite store cache |
| `MultiRepositoryWatcher` | `mcp_server/watcher_multi_repo.py` | Watches files and commits of registered repos; owns the `WatcherSweeper` |
| `initialize_stateless_services()` | `mcp_server/cli/bootstrap.py` | In-process boot helper; returns `(StoreRegistry, RepoResolver, dispatcher, RepositoryRegistry, GitAwareIndexManager)` |

### Cross-Repo Search Architecture (P14)

`mcp_server/dispatcher/cross_repo_coordinator.py` holds the cross-repo search code. No MCP tool calls it: each `search_code` or `symbol_lookup` call searches one repository. Key P14 additions:

- **Reranker wiring** (IF-0-P14-1): `CrossRepositoryCoordinator.__init__` accepts an injected `IReranker` (defined in `mcp_server/indexer/reranker.py`). When none is injected and `enable_reranking=True`, it falls back to `RerankerFactory.create_default()` wrapped in a try/except so a missing factory degrades gracefully to `reranker=None`.
- **Dependency graph** (IF-0-P14-2): `_get_repository_dependencies(repo_id)` now returns resolved repo IDs via the `mcp_server/dependency_graph/` package (`parsers.py`, `aggregator.py`, ecosystem parsers for Python/npm/Go/Cargo).
- **Schema migration** (IF-0-P14-3): Every artifact manifest carries a `schema_version` field. `mcp_server/storage/schema_migrator.py::SchemaMigrator.migrate_artifact(extracted_dir, from_version, to_version)` migrates an extracted artifact, but the download path does not call it; `SQLiteStore` upgrades older databases when it opens them. `IndexArtifactDownloader.check_compatibility` (`mcp_server/artifacts/artifact_download.py`) raises `UnknownSchemaVersionError` for unrecognised versions.
- **Artifact publishing** (IF-0-P14-4): `ArtifactPublisher.publish_on_reindex` always publishes full snapshots. `mcp_server/artifacts/delta_policy.py::DeltaPolicy.decide(compressed_size_bytes, previous_artifact_id)` and its `MCP_ARTIFACT_FULL_SIZE_LIMIT` (default `524288000` bytes / 500 MB) are not connected to it, so the variable has no effect at present.
- **Watcher sweep** (IF-0-P14-5): `mcp_server/watcher/sweeper.py::WatcherSweeper` runs a full-tree scan every `MCP_WATCHER_SWEEP_MINUTES` (default 60) to recover inotify/FSEvents drops. `mcp_server/watcher_multi_repo.py` starts/stops the sweeper. The sweep, the full index walk and `index_file` decide which files are stored through one predicate (`mcp_server/indexing/admission.py`, `EnhancedDispatcher.index_admission_reason`); change file admission there, never in one caller (Consiliency/Code-Index-MCP#114). `move_file` in `dispatcher_enhanced.py` is wrapped in `two_phase_commit` and raises `IndexingError` if removing the old vectors fails; a failed re-embed returns an `ERROR` result.

### Setup Steps

1. Set `MCP_ALLOWED_ROOTS` to include all repo parent directories.
2. Optionally set `MCP_CLIENT_SECRET` for authentication.
3. Start the server: `mcp-index stdio` (with 1Password secret references in `.mcp.env`: `op run --env-file=.mcp.env -- mcp-index stdio`)
4. Register each repo: `mcp-index repository register <path>`
5. Pass `repository=<name>` to `search_code` / `symbol_lookup` to scope queries per repo.

## ESSENTIAL_COMMANDS

```bash
# Build & Install
uv sync --locked --extra dev    # Install locked dependencies and dev tools
source .venv/bin/activate       # The make targets below need the dev tools on PATH

# Testing
make test                       # Run unit tests
make test-all                   # Run tests with coverage (no integration or slow tests)
make coverage                   # Generate coverage report
pytest tests -m benchmark --benchmark-enable --benchmark-only --no-cov  # Run performance benchmarks
make agent-gate                 # Pre-PR gate (make agent-affected picks fast or gate from the changed files)

# Code Quality
make agent-lint-local           # Check black, isort, flake8 and new mypy findings
make format                     # Format code (black, isort)
make security                   # Run security checks (safety, bandit)

# Development
mcp-index serve --reload        # FastAPI admin on 127.0.0.1:8765; needs JWT_SECRET_KEY and DEFAULT_ADMIN_PASSWORD
make clean                      # Clean up temporary files

# Docker
docker build -f docker/dockerfiles/Dockerfile.production -t mcp-server:latest .  # Build Docker image

# Architecture
docker run --rm -p 8080:8080 -v "$(pwd)/architecture":/usr/local/structurizr structurizr/lite

# MCP Search Commands (check readiness first)
# Find symbol definition
mcp__code-index-mcp__symbol_lookup(symbol="ClassName")

# Search code text
mcp__code-index-mcp__search_code(query="def process_file", limit=10)

# Semantic search
mcp__code-index-mcp__search_code(query="error handling logic", semantic=true)

# Check index status
mcp__code-index-mcp__get_status()

# List all language plugins
mcp__code-index-mcp__list_plugins()
```

## Architecture Context

C4 model: Structurizr DSL in `architecture/workspace.dsl`, PlantUML component diagrams in `architecture/level4/`.

## CODE_STYLE_PREFERENCES

```python
# Discovered from pyproject.toml and Makefile
# Formatting: black + isort
# Linting: flake8 + mypy + pylint
# Type hints: Required for all functions
# Docstrings: Required for public APIs

# Function naming (discovered patterns)
def get_current_user(request: Request) -> TokenData:
def cache_symbol_lookup(query_cache: QueryResultCache):
def require_permission(permission: Permission):

# Class naming (discovered patterns)  
class FileWatcher:
class AuthenticationError(Exception):
class SecurityError(Exception):

# File naming patterns
# test_*.py for tests
# *_manager.py for managers
# *_middleware.py for middleware
```

## ARCHITECTURAL_PATTERNS

```python
# MCP Search Pattern: use indexed MCP search when readiness is ready
# Step 1: Check get_status readiness or handle index_unavailable/native_search
# Step 2: Search with MCP when ready
results = mcp__code-index-mcp__search_code(query="text")["results"]  # the text content of a plain search is the bare list
# Step 3: Read specific files from results
for result in results:
    content = read_file(result['file'])

# Plugin Pattern: Language plugins implement IPlugin (mcp_server/plugin_base.py)
class Plugin(IPlugin):
    def supports(self, path) -> bool
    def indexFile(self, path, content: str) -> IndexShard
    def getDefinition(self, symbol: str) -> SymbolDef | None
    def findReferences(self, symbol: str) -> Iterable[Reference]
    def search(self, query: str, opts=None) -> Iterable[SearchResult]

# MCP STDIO tools — primary surface for LLM tool calls
# search_code(query, repository=None, semantic=False, fuzzy=False, limit=20, ...)
# symbol_lookup(symbol, repository=None)
# summarize_sample(paths=None, n=3, persist=False, repository=None)
# reindex(path=None, repository=None)
# write_summaries(limit=500, repository=None)
# get_status(), list_plugins(), handshake(secret)

# Tree-sitter Integration: Use TreeSitterWrapper for parsing
from mcp_server.utils.treesitter_wrapper import TreeSitterWrapper

# Error Handling: MCP tools return structured errors; most also have a "code"
{"error": "...", "code": "..."}

# Testing: pytest with fixtures; normal discovery enforces the current 35% floor.
# The bounded reporting commands enforce no floor.
def test_plugin_functionality(plugin_fixture):
```

## NAMING_CONVENTIONS

```bash
# Functions: snake_case
get_current_user, cache_symbol_lookup, require_permission

# Classes: PascalCase
FileWatcher, AuthenticationError, IPlugin

# Files: snake_case.py
gateway.py, plugin_manager.py, security_middleware.py

# Tests: test_*.py
test_python_plugin.py, test_dispatcher.py, test_gateway.py

# Directories: snake_case
mcp_server/, plugin_system/, dependency_graph/
```

## DEVELOPMENT_ENVIRONMENT

```bash
# Python Version: 3.14+ (from pyproject.toml requires-python = ">=3.14")
# Virtual Environment: Required (managed by uv)
uv sync --locked --extra dev  # install locked core + development dependencies
# Or for a specific extras set:
uv sync --locked --extra dev --extra semantic

# BAML summarization uses v1 0.28.0. Match the baml-bridge pin and regenerate
# the checked-in SDK after editing baml_src/; never hand-edit baml_sdk/. The
# script rebuilds baml_sdk/ from scratch and bakes BAML run recording off
# (opt in with MCP_BAML_TELEMETRY; see docs/SUPPORT_MATRIX.md). It needs the
# baml 0.28.0 toolchain on PATH or in BAML_TOOLCHAIN. When the BAML version changes,
# run `baml agent install` too, and commit both baml-core skill files.
# The baml-core skill suggests commands that need care here: never run plain
# `baml generate` (it turns recording back on in baml_sdk/), set BAML_TELEMETRY=off
# for other direct `baml` commands, and ask first before one that calls a paid model.
uv run --locked --extra dev python scripts/generate_baml_sdk.py

# No pre-commit hooks are configured; run these before committing
make agent-lint-local  # Check formatting, flake8 and new mypy findings
make format   # Auto-format code
```

## TEAM_SHARED_PRACTICES

```bash
# Testing: run the affected test files while working, make agent-gate once before a pull request
pytest tests/<affected_test_file>.py --no-cov

# Documentation: Update AGENTS.md when adding new patterns
# Plugin Development: Implement the IPlugin interface
# Error Messages: Include context and suggested fixes
# Performance: Target <100ms symbol lookup, <500ms search

# Code Review: Focus on
# - Type hints for all functions
# - Comprehensive error handling  
# - Coverage scope and exclusions reported honestly; do not lower existing gates
# - Documentation updates
``` 
## DOCUMENTATION_MAINTENANCE_COMMANDS
Custom commands for documentation maintenance:
- `/project:analyze-docs` - Print the state of the documentation
- `/project:update-docs` - Compare the documentation with the code and correct it by hand

**Documentation**:
- Implementation details: `docs/tools/documentation-commands.md`
- Workflow guide: `docs/guides/documentation-workflow.md`
- Roadmap template: `docs/templates/roadmap-next-steps-template.md`

**Usage**: Only when a person asks for it. Read the command file first and run no block that rewrites a file without checking its result.
