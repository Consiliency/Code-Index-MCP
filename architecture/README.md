# Code-Index-MCP Architecture Documentation

## Overview
This directory contains the C4 model, the PlantUML diagrams and the design documents of
Code-Index-MCP. Most of them date from 2025, and some describe designs that have changed since.
For what the current version supports, see [docs/SUPPORT_MATRIX.md](../docs/SUPPORT_MATRIX.md).

## Current Architecture Status
- **Languages**: 47 in the registry (`mcp_server/plugins/language_registry.py`). 15 have a
  plugin that runs in the default sandbox mode; the others need `MCP_PLUGIN_SANDBOX_DISABLE=1`.
- **Interfaces**: MCP over STDIO is the primary interface; the FastAPI gateway is for
  administration and debugging.
- **Storage**: one SQLite index with FTS5 per repository, in `<repository>/.mcp-index/`
- **Semantic Search**: optional; a configured embedding provider and Qdrant in
  server or file mode
- **Updates**: file watching with Watchdog and polling of the tracked git branch

## Recent Architectural Updates (January 2025)

> **Historical record — January 2025 — may not reflect current behavior**

Registered repositories now keep their index in `<repository>/.mcp-index/`.

### Local Index Storage
The system now uses local index storage architecture:

- **Default Location**: Indexes stored at `.indexes/{repo_hash}/{branch}_{commit}.db` relative to MCP server
- **Repository Isolation**: Each repository gets a unique hash-based directory
- **Version Management**: Multiple versions per branch supported
- **Automatic Discovery**: MCP server automatically finds indexes based on git remote
- **Migration Tool**: Simple script to move existing indexes to local storage
- **Configurable**: Can override location with MCP_INDEX_STORAGE_PATH environment variable

Benefits:
- Indexes stay out of git (`.indexes/` is in this repository's .gitignore)
- Self-contained MCP server with all data in one place
- Easy to backup or move entire MCP installation
- No dependency on home directory or user-specific paths
- Simplified deployment and distribution

## Recent Architectural Updates (June 10, 2025)

> **Historical record — June 2025 — may not reflect current behavior**

### Enhanced Search Pipeline
The system now includes a sophisticated multi-stage search pipeline:

1. **Initial Retrieval**: BM25, semantic, and fuzzy search run in parallel
2. **Result Fusion**: Reciprocal rank fusion combines results
3. **Reranking**: Optional reranking stage for relevance improvement
4. **Metadata Preservation**: All original metadata maintained through pipeline

### Security Architecture
New security layers for index sharing:

- **Gitignore Filtering**: Automatic exclusion of sensitive files
- **Pattern-Based Security**: Support for .mcp-index-ignore patterns
- **Audit Logging**: Track all excluded files for compliance
- **Secure Export Pipeline**: Filtered database creation before sharing

### Contextual Embeddings
Advanced document understanding capabilities:

- **Adaptive Chunking**: Token-based sizing instead of character limits
- **Context Windows**: Include surrounding text for better understanding
- **Hierarchical Structure**: Preserve document relationships
- **Performance**: 35-67% reduction in retrieval failures

## Architecture Documentation Structure

### 📄 Unified C4 Model
- **workspace.dsl** - Complete Structurizr DSL workspace containing all C4 levels:
  - Level 1: System Context
  - Level 2: Container Diagram
  - Level 3: Component Diagrams
  - Level 4: Code (see PlantUML diagrams)
  - Dynamic Views: Indexing, Search and MCP request flows
  - System Landscape

### 📋 Supporting Documentation
- **data_model.md** - Data structures, schemas, and storage design
- **performance_requirements.md** - Performance specifications and benchmarks
- **security_model.md** - Security architecture and considerations
- **document_processing_architecture.md** - Document processing plugin architecture
- **specialized_plugins_architecture.md** - Specialized language plugin details
- **path_management_architecture.md** - Path management and file tracking (historical design)
- **portable_index_architecture.md** - Index artifact portability and sharing
- **index_artifact_architecture.md** - GitHub artifact-based index distribution
- **multi_repository_architecture.md** - Multi-repository search and management (historical design)
- **CONTEXTUAL_EMBEDDINGS_ARCHITECTURE_SUMMARY.md** - Contextual embeddings summary
- **implementation-status.md** - Implementation status of June 2025 (historical)
- **AGENTS.md** - AI agent-specific architecture guidance
- **CLAUDE.md** - Navigation stub for AI agents

### 📊 Level 4 - Code Diagrams (PlantUML)
The `level4/` directory contains 43 class and interface diagrams, among them:

#### Core System Components
- **api_gateway_actual.puml** - FastAPI/MCP gateway implementation
- **dispatcher_actual.puml** - Request routing and caching
- **enhanced_dispatcher.puml** - Enhanced dispatcher with dynamic loading
- **indexer_actual.puml** - Indexing engine details
- **storage_actual.puml** - SQLite and Qdrant integration
- **file_watcher.puml** - File system monitoring

#### Plugin System
- **plugin_system_actual.puml** - Plugin architecture overview
- **plugin_factory.puml** - Dynamic plugin creation system
- **generic_plugin.puml** - GenericTreeSitterPlugin architecture
- **python_plugin_actual.puml** - Enhanced Python plugin
- **js_plugin_actual.puml** - JavaScript/TypeScript plugin
- **c_plugin_actual.puml** - C language plugin
- **shared_interfaces.puml** - Common plugin interfaces
- **shared_utilities.puml** - Utility classes

## Key Architectural Components

### 1. Language Support Architecture
- **Specific plugins, default sandbox mode**: Python, JavaScript, TypeScript, C, C++, Dart,
  HTML, CSS, Java (needs the `java` extra), Go, Rust, C#, Swift, Kotlin, Markdown
- **Only with `MCP_PLUGIN_SANDBOX_DISABLE=1`**: plain text and 31 languages through
  `GenericTreeSitterPlugin`, such as Ruby, PHP, Scala, Haskell, Elixir and Erlang

### 2. Plugin Factory Pattern
- **Dynamic Loading**: Plugins loaded on-demand based on file type
- **Caching**: Plugin instances cached per repository
- **Configuration**: Language-specific settings in registry
- **Fallback**: Generic tree-sitter plugin for registry languages without a specific plugin;
  a file extension outside the registry gets no plugin

### 3. Semantic Search Integration
- **Embeddings**: Configurable by profile. The default is `oss_high`, or a built-in Voyage
  profile (`voyage-code-3`) if there is no profile file
- **Vector Storage**: Qdrant, with a separate collection per repository, profile and index generation
- **Search modes**: `search_code` runs lexical (FTS5), semantic or fuzzy search, one per
  request. The gateway's `hybrid` mode fuses BM25 and fuzzy results.

### 4. Performance Optimizations
- **Lazy Loading**: Parsers loaded only when needed
- **Incremental Updates**: Only changed files re-indexed

## Viewing the Architecture

### Structurizr DSL
To view the C4 diagrams from workspace.dsl:

1. **Using Structurizr Lite** (recommended):
   ```bash
   docker run -it --rm -p 8080:8080 \
     -v "$(pwd)/architecture":/usr/local/structurizr \
     structurizr/lite
   ```
   Then open http://localhost:8080

2. **Using Structurizr CLI**:
   ```bash
   structurizr-cli export -workspace workspace.dsl -format plantuml
   ```

3. **Online**: Upload workspace.dsl to https://structurizr.com/dsl

### PlantUML Diagrams
View the Level 4 diagrams in the `level4/` directory using:
- PlantUML extension in VS Code
- Online at http://www.plantuml.com/plantuml
- Command line: `plantuml level4/*.puml`

## Architecture Principles

1. **Plugin-Based Extensibility**: Easy to add new language support
2. **Local-First Processing**: Parsing and text indexing happen locally; semantic indexing
   sends content to the configured model endpoints
3. **Performance at Scale**: Handles large codebases efficiently
4. **Language Agnostic Core**: Same interfaces for all languages
5. **Semantic Understanding**: AI-powered code comprehension

## Project Organization Updates (January 2025)

> **Historical record — January 2025 — may not reflect current behavior**

### Directory Structure Refactoring
The project underwent a major directory reorganization for improved maintainability:

- **Root Directory Consolidation**: Reduced from 44+ files to ~30 essential files
- **Organized Scripts**: Scripts moved to logical subdirectories:
  - `scripts/cli/` - Command-line interfaces (mcp_cli.py, mcp_server_cli.py)
  - `scripts/utilities/` - Utility scripts for indexing, analysis, and management
  - `scripts/development/` - Development tools (scaffolding, setup)
  - `scripts/testing/` - Test runners and validation scripts
- **Docker Organization**: All Docker files moved to `docker/` with subdirectories:
  - `docker/compose/` - Docker Compose configurations by environment
  - `docker/dockerfiles/` - All Dockerfile variants
- **Test Organization**: Test fixtures and data moved to `tests/fixtures/`
- **Documentation**: Comprehensive docs in `docs/` with categorized subdirectories

See [docs/PROJECT_STRUCTURE.md](../docs/PROJECT_STRUCTURE.md) for the complete structure.

### Test Suite Maintenance
Following the directory refactoring, the test suite was updated to maintain full compatibility:
- Fixed import paths for moved modules
- Added missing `language` property to IPlugin interface
- Created DocumentProcessingError exception class  
- Corrected method signatures for store_file calls
- Updated test expectations to match plugin behavior

## Recent Updates (June 2025)

> **Historical record — June 2025 — may not reflect current behavior**

### Dispatcher Performance Fixes (June 24)
- **Timeout Protection**: Added 5-second timeout to prevent plugin loading hangs
- **BM25 Bypass**: Direct SQLite search when plugins unavailable (< 100ms)
- **Simple Dispatcher**: New lightweight alternative for BM25-only deployments
- **Qdrant Server Mode**: Automatic server/file mode switching
- **Git Synchronization**: Index metadata tracks commits and branches
- **Environment Configuration**: 
  - `MCP_USE_SIMPLE_DISPATCHER=true` for lightweight mode
  - `MCP_PLUGIN_TIMEOUT=5` to configure timeout (no effect at present)
  - `QDRANT_USE_SERVER=true` for server mode

### Major Enhancements (June 10)
- **48 Language Support**: 13 specialized plugins + 35 via GenericTreeSitterPlugin
- **Enhanced Dispatcher**: Dynamic plugin loading with lazy initialization
- **Plugin Factory Pattern**: Automatic language detection and plugin creation
- **Query Caching**: Significant performance improvements for tree-sitter queries
- **Robust Error Handling**: Graceful degradation when services unavailable
- **Path Resolution**: Fixed relative/absolute path handling
- **Plugin Compatibility**: Resolved interface issues between plugins and dispatcher
- **Specialized Plugins**: Added Java, Go, Rust, C#, Swift, Kotlin, TypeScript support
- **Document Processing**: Markdown and PlainText plugins for documentation indexing
- **Contextual Embeddings**: Language-aware embeddings that understand code relationships
  - Type context from specialized plugins enhances search accuracy
  - Import graphs and dependencies improve result relevance
  - Framework-specific patterns enable domain-aware searches
  - Cross-file relationships provide comprehensive results
- **Ignore Pattern Support**: Comprehensive filtering across all operations
  - MCP reindex now uses enhanced dispatcher's index_directory method
  - File watcher applies ignore patterns in real-time
  - Secure index export filters gitignored files automatically

### Production-Ready Features
- **Dynamic Loading**: Plugins loaded on-demand for optimal performance
- **Fallback Mechanisms**: System continues working even without external services
- **Cross-Language Search**: Unified search across all supported languages
- **Real-World Testing**: Validated with large codebases (httpie, lodash, etc.)

## Next Steps

For extending the architecture:
1. Review workspace.dsl for system overview
2. Check data_model.md for storage schemas
3. See performance_requirements.md for benchmarks
4. Refer to AGENTS.md for AI integration patterns