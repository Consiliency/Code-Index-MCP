# Multi-Path Index Discovery

`IndexDiscovery` (`mcp_server/utils/index_discovery.py`) looks for an index in several
folders. The HTTP gateway (`mcp-index serve`) does this when it starts, and
`mcp-index preflight` checks what it would find, and also the registered index of the
checkout. The STDIO server does not choose its
index this way. The index of a registered repository is recorded in the registry, see
[Local Index Storage](LOCAL_INDEX_STORAGE.md).

The search runs only if the repository has a `.mcp-index.json` without
`"enabled": false`, or a `.mcp-index/` folder. `MCP_INDEX_ENABLED=false` turns it off.

## Search Order

1. `.indexes/{repo_hash}`
2. `.mcp-index`
3. `/workspaces/{project}/.indexes`
4. `test_indexes/{repo}`
5. `~/.mcp/indexes/{repo_hash}`
6. `/tmp/mcp-indexes/{repo_hash}`

If `GITHUB_WORKSPACE`, `WORKSPACE_ROOT` or a folder in `/workspaces` names a workspace,
its `.indexes` folder comes first. Relative paths start at the working directory.

In each folder the search tries `code_index.db`, then `current.db`. The first SQLite
file with a `files` table is used. The gateway also checks the schema version and the
embedding model, see [Index Manifest Contract](INDEX_MANIFEST_CONTRACT.md).

## Configuration

```bash
# Replace the list above (colon-separated)
export MCP_INDEX_PATHS="/custom/path:test_indexes/{repo}:.mcp-index"
```

`MCP_ENABLE_MULTI_PATH` has no effect. The variables in a path are:

- `{repo_hash}`: first 12 characters of the SHA-256 of the `origin` URL
- `{repo}`: last part of the `origin` URL, including `.git` if the URL ends with it
- `{project}`: name of the folder in `/workspaces`

Without an `origin`, the name of the repository folder replaces the URL. A path whose
variable has no value is skipped.

## Python

```python
from mcp_server.utils.index_discovery import IndexDiscovery

discovery = IndexDiscovery(workspace_root)
index_path = discovery.get_local_index_path()    # None if there is none
info = discovery.get_index_info()                # info["search_paths"], info["found_at"]
indexes = discovery.find_all_indexes()           # every index in the search paths
```

Tests: `tests/test_index_discovery.py`.

## No Index Found

```bash
mcp-index repository register .
mcp-index repository sync
```
