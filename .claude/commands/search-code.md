# Search Code Patterns

Search for literal terms or concepts across the entire codebase using the MCP index.
Use indexed results as authoritative only when repository readiness is `ready`.
If `search_code` returns `index_unavailable` with
`safe_fallback: "native_search"`, use native `rg`/file search and follow the
readiness remediation, such as `reindex`.

## Usage
```
/search-code <terms> [options]
```

## Examples
- `/search-code "def process_file"` - Find code that contains these terms
- `/search-code "error handling" semantic` - Semantic search for error handling patterns
- `/search-code "import torch"` - Find all files importing torch

## Options
- `semantic` - Enable semantic search for concept queries
- `limit=N` - Limit results (default: 20)
- `fuzzy` - Match misspelled terms; not together with `semantic`
- `repository=X` - ID, name or path of a registered repository
- `role`, `source_type`, `friction_categories`, `history_labels`, `history_repos`,
  `include_source_metadata` - see the input schema of the tool

## Implementation
This command uses `mcp__code-index-mcp__search_code` with these features:
- Literal terms; for regular expressions use native `rg`
- Semantic search with the embeddings of the active profile
- Context snippets; lexical hits mark the terms with `<mark>`

Ready indexes return ordinary `results: []` for no matches. Non-ready indexes
return `index_unavailable`, where `native_search` is expected until remediation
is complete.
