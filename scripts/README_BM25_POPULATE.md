# BM25 Index Population Script

`populate_bm25_index.py` does not work at present. It stops at start with an
`AttributeError`, because `PluginLoader` has no `discover_plugins` method.

Text search does not need this script: `mcp-index repository sync` builds the
full-text index. See [Getting Started](../docs/GETTING_STARTED.md).
