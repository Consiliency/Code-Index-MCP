# Data Model

## Overview
This document defines the data structures and storage schema for Code-Index-MCP's multi-language indexing system. The system uses SQLite for files, symbols and chunks, with FTS5 for text search, and Qdrant for vector embeddings. Each index generation has its own SQLite file.

The tables are created in `mcp_server/storage/sqlite_store.py`. The languages are listed in `mcp_server/plugins/language_registry.py`; `docs/SUPPORT_MATRIX.md` says which are supported.

## Core Entities

### Repository
```sql
CREATE TABLE repositories (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    metadata JSON,
    tracked_branch TEXT,
    git_common_dir TEXT
);
```

### File
```sql
CREATE TABLE files (
    id INTEGER PRIMARY KEY,
    repository_id INTEGER NOT NULL,
    path TEXT NOT NULL, -- Absolute path (for backward compatibility)
    relative_path TEXT NOT NULL, -- Primary identifier for portability
    language TEXT,
    size INTEGER,
    hash TEXT, -- File hash (for change detection)
    content_hash TEXT, -- Content hash (for move detection)
    last_modified TIMESTAMP,
    indexed_at TIMESTAMP,
    is_deleted BOOLEAN DEFAULT FALSE, -- Soft delete flag
    deleted_at TIMESTAMP,
    metadata JSON,
    FOREIGN KEY (repository_id) REFERENCES repositories(id),
    UNIQUE(repository_id, relative_path) -- Changed from path to relative_path
);

CREATE INDEX idx_files_language ON files(language);
CREATE INDEX idx_files_hash ON files(hash);
CREATE INDEX idx_files_content_hash ON files(content_hash);
CREATE INDEX idx_files_deleted ON files(is_deleted);
CREATE INDEX idx_files_relative_path ON files(relative_path);
```

### File Move Tracking
```sql
CREATE TABLE file_moves (
    id INTEGER PRIMARY KEY,
    repository_id INTEGER NOT NULL,
    old_relative_path TEXT NOT NULL,
    new_relative_path TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    moved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    move_type TEXT CHECK(move_type IN ('rename', 'relocate', 'restructure')),
    FOREIGN KEY (repository_id) REFERENCES repositories(id) ON DELETE CASCADE
);

CREATE INDEX idx_moves_content_hash ON file_moves(content_hash);
CREATE INDEX idx_moves_timestamp ON file_moves(moved_at);
CREATE INDEX idx_moves_old_path ON file_moves(old_relative_path);
CREATE INDEX idx_moves_new_path ON file_moves(new_relative_path);
```

### Symbol
```sql
CREATE TABLE symbols (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL, -- function, class, variable, section, paragraph, etc.
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    column_start INTEGER,
    column_end INTEGER,
    signature TEXT,
    documentation TEXT,
    token_count INTEGER,
    token_model TEXT DEFAULT 'cl100k_base',
    metadata JSON,
    FOREIGN KEY (file_id) REFERENCES files(id)
);

CREATE INDEX idx_symbols_name ON symbols(name);
CREATE INDEX idx_symbols_kind ON symbols(kind);
CREATE INDEX idx_symbols_file ON symbols(file_id);
CREATE INDEX idx_symbols_token_count ON symbols(token_count);
```

### Chunks
Chunks of code and of documents are in the same table.
```sql
CREATE TABLE code_chunks (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL,
    symbol_id INTEGER,
    content TEXT NOT NULL,
    content_start INTEGER NOT NULL,
    content_end INTEGER NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    chunk_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    treesitter_file_id TEXT NOT NULL,
    symbol_hash TEXT,
    definition_id TEXT,
    token_count INTEGER,
    token_model TEXT DEFAULT 'cl100k_base',
    chunk_type TEXT NOT NULL DEFAULT 'code',
    language TEXT,
    node_type TEXT,
    parent_chunk_id TEXT,
    depth INTEGER DEFAULT 0,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    metadata JSON,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (file_id) REFERENCES files(id) ON DELETE CASCADE,
    FOREIGN KEY (symbol_id) REFERENCES symbols(id) ON DELETE SET NULL,
    UNIQUE(file_id, chunk_id)
);
```

### Other Tables
- `chunk_summaries`: generated summaries, keyed by `chunk_hash`
- `semantic_points`: which Qdrant point belongs to which chunk, per profile
- `pending_vector_deletions`: Qdrant points that still have to be deleted
- `index_config`: key/value settings of the index
- `embeddings`: in the schema, not filled; the vectors are in Qdrant
- `bm25_content`, `bm25_symbols`, `bm25_documents`, `bm25_index_status`: created by the HTTP gateway only (`mcp_server/indexer/bm25_indexer.py`)

### Import/Include
The table is in the schema but is not filled.
```sql
CREATE TABLE imports (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL,
    imported_path TEXT NOT NULL,
    imported_name TEXT,
    alias TEXT,
    line_number INTEGER,
    is_relative BOOLEAN,
    metadata JSON,
    FOREIGN KEY (file_id) REFERENCES files(id)
);

CREATE INDEX idx_imports_file ON imports(file_id);
CREATE INDEX idx_imports_path ON imports(imported_path);
```

### Reference
The server's own index builds leave this table empty.
```sql
CREATE TABLE symbol_references (
    id INTEGER PRIMARY KEY,
    symbol_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    column_number INTEGER,
    reference_kind TEXT, -- call, read, write, etc.
    metadata JSON,
    FOREIGN KEY (symbol_id) REFERENCES symbols(id),
    FOREIGN KEY (file_id) REFERENCES files(id)
);

CREATE INDEX idx_references_symbol ON symbol_references(symbol_id);
CREATE INDEX idx_references_file ON symbol_references(file_id);
```

## Search Indices

### Full-Text Search with BM25
```sql
-- Symbol search
CREATE VIRTUAL TABLE fts_symbols USING fts5(
    name,
    documentation,
    content=symbols,
    content_rowid=id
);

-- Code content search
CREATE VIRTUAL TABLE fts_code USING fts5(
    content,
    file_id UNINDEXED
);

-- BM25 example: a better match has a smaller rank
SELECT file_id, snippet(fts_code, 0, '<mark>', '</mark>', '...', 20)
FROM fts_code
WHERE fts_code MATCH ?
ORDER BY rank
LIMIT 20;
```

### Fuzzy Search
```sql
CREATE TABLE symbol_trigrams (
    symbol_id INTEGER NOT NULL,
    trigram TEXT NOT NULL,
    FOREIGN KEY (symbol_id) REFERENCES symbols(id)
);

CREATE INDEX idx_trigrams ON symbol_trigrams(trigram);
CREATE INDEX idx_trigrams_symbol_id ON symbol_trigrams(symbol_id);
```

## Vector Storage (Qdrant)

### Collections
For a registered repository the collection name is `ci__{repo_hash}__{profile}__{lineage}` (`mcp_server/artifacts/semantic_namespace.py`). Vector size and distance come from the semantic profile, for example 4096 and `dot` for `oss_high` in `code-index-mcp.profiles.yaml`.

### Point Payload
- File: `file`, `relative_path`, `language`, `is_deleted`
- Chunk: `chunk_id`, `source_chunk_id`, `chunk_index`, `chunk_total`, `subchunk_index`, `subchunk_total`, `chunk_role`, `content`, `content_hash`, `embedding_text`
- Symbol: `symbol`, `kind`, `signature`, `line`, `span`, `parent_class`, `parent_symbol`
- If known: `qualified_name`, `semantic_path`, `signature_text`, `semantic_text`, `imports`, `calls`, `dependencies`

A file can also have one point with `kind` `file_summary`.

## Cache Tables
Both tables are in the schema but are not filled.

### Query Cache
```sql
CREATE TABLE query_cache (
    query_hash TEXT PRIMARY KEY,
    query_text TEXT NOT NULL,
    result JSON NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP NOT NULL,
    hit_count INTEGER DEFAULT 0
);

CREATE INDEX idx_cache_expires ON query_cache(expires_at);
```

### Parse Cache
```sql
CREATE TABLE parse_cache (
    file_hash TEXT PRIMARY KEY,
    ast JSON NOT NULL,
    parser_version TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

## Index Versioning
The current schema version is 7 (`SQLiteStore.SCHEMA_VERSION`). Migrations are in `mcp_server/storage/migrations/`.

### Schema Version
```sql
CREATE TABLE schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    description TEXT
);
```

### Migration Log
```sql
CREATE TABLE migrations (
    id INTEGER PRIMARY KEY,
    version_from INTEGER,
    version_to INTEGER,
    executed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    duration_ms INTEGER,
    status TEXT
);
```

## Query Examples

### Find Symbol Definition
```sql
SELECT s.*, f.path
FROM symbols s
JOIN files f ON s.file_id = f.id
WHERE s.name = ? AND s.kind = 'function';
```

### Find All References
```sql
SELECT r.*, f.path, s.name
FROM symbol_references r
JOIN files f ON r.file_id = f.id
JOIN symbols s ON r.symbol_id = s.id
WHERE s.name = ?;
```

## Graph
Dependency graphs are built in memory from source files (`mcp_server/graph/`) and served by the HTTP gateway under `/graph/*`. They are empty until an admin calls `POST /graph/initialize`, and are not stored in a database.
