# MCP Tools Quick Reference

Quick reference for the MCP (Model Context Protocol) tools of Code-Index-MCP.
Indexed search is authoritative only when repository readiness is `ready`. If
`search_code` or `symbol_lookup` returns `index_unavailable` with
`safe_fallback: "native_search"`, use native search and follow the remediation,
such as `reindex`.

## Available MCP Tools

### 1. Symbol Lookup
```python
mcp__code-index-mcp__symbol_lookup(symbol="ClassName")
```
- **Purpose**: Find exact definitions of classes, functions, methods, variables
- **Returns**: File path, line number, signature, documentation

### 2. Code Search
```python
mcp__code-index-mcp__search_code(query="pattern", limit=10, semantic=false)
```
- **Purpose**: Search literal terms, or concepts with `semantic=true`
- **Features**: Semantic search, `fuzzy=true` for misspelled terms, context snippets. Regular expressions are not supported
- **Semantic**: Needs summaries and vectors; without them the answer is `semantic_not_ready`
- **Limit**: 20 results by default
- **Other options**: `role`, `source_type`, `friction_categories`, `history_labels`, `history_repos`, `include_source_metadata`. `semantic` and `fuzzy` exclude each other

### 3. Index Status
```python
mcp__code-index-mcp__get_status()
```
- **Purpose**: Check index health and statistics
- **Returns**: Indexed files, languages, plugin status, repository readiness

### 4. List Plugins
```python
mcp__code-index-mcp__list_plugins()
```
- **Purpose**: See the supported languages and the state of each plugin
- **Returns**: Language list with plugin availability. A language with the state `unsupported` is off in the default plugin sandbox

### 5. Reindex
```python
mcp__code-index-mcp__reindex(path="specific/path")
```
- **Purpose**: Update index after file changes
- **Use**: After major edits or new files. A `path` needs a `ready` repository; otherwise reindex the whole repository without `path`

### 6. Other Tools
- `summarize_sample`: Summarize a few files to check quality. Stores nothing unless `persist=true`
- `write_summaries`: Summarize all chunks that have no summary, 500 per call by default
- `handshake`: Authenticate the session. Needed first only when the server sets `MCP_CLIENT_SECRET`

### Choosing the Repository
`symbol_lookup`, `search_code`, `reindex`, `write_summaries` and `summarize_sample`
take an optional `repository`: the ID, name or path of a registered repository.

## Search Strategy

### Use MCP Indexed Search When Readiness Is `ready` For:
- Finding symbol definitions
- Searching for literal terms
- Understanding code relationships
- Locating usage examples
- Semantic concept searches

### Use Native Search For:
- Non-ready repositories
- Query responses with `code: "index_unavailable"`
- Any response carrying `safe_fallback: "native_search"`
- Work while `reindex` or other remediation is pending
- Regular expressions and file names

## Examples

### Find where a function is used:
```python
mcp__code-index-mcp__search_code(query="process_file", limit=20)
```

### Understand authentication flow:
```python
mcp__code-index-mcp__search_code(query="authentication flow", semantic=true)
```

### Check what's indexed:
```python
mcp__code-index-mcp__get_status()
```

Remember: check readiness first;
`index_unavailable` means `native_search` is the safe fallback.
