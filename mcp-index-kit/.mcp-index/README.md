# MCP Index Directory

This directory contains the code index for this repository, managed by the MCP Index Kit.

## Contents

- `current.db`, or a file in `generations/` after a rebuild - SQLite database with the code symbols and the search index
- `.index_metadata.json` - Embedding metadata; only with semantic search

## Usage

The GitHub workflow only uploads an archive; it does not fill this directory. To
build the index here:

```bash
pip install index-it-mcp==1.6.0
mcp-index grammars prefetch
export SEMANTIC_SEARCH_ENABLED=false   # unless a semantic provider is configured
# Once: add .mcp-index/ to .gitignore and commit that; the index contains your source text
mcp-index repository register .
mcp-index repository sync
```

Then connect your MCP client to `mcp-index stdio`.

## Disabling

- The workflow: set the GitHub Actions variable `MCP_INDEX_ENABLED` to `false`, or
  delete `.github/workflows/mcp-index.yml`.
- All indexing of this repository: set `"enabled": false` in `.mcp-index.json`.
  Version 1.6.0 does not honour this in every command. The workflow does not read
  this file, so turn it off too.

## More Information

Visit https://github.com/Consiliency/Code-Index-MCP for more details.
