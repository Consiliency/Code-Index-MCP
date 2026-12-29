# Path Management

`mcp_server/core/path_utils.py` (`PathUtils`) and `scripts/setup_environment.py`
keep machine-specific paths out of tracked files.

## PathUtils

- `get_workspace_root()`: `MCP_WORKSPACE_ROOT`, else the nearest folder with `.git`
- `get_index_storage_path()`: `MCP_INDEX_STORAGE_PATH`, else `.indexes` in the workspace
- `get_repo_registry_path()`: `MCP_REPO_REGISTRY`, else `~/.mcp/repository_registry.json`
- `get_temp_path()`: `MCP_TEMP_PATH`, else the system's temporary folder
- `get_log_path()`: `MCP_LOG_PATH`, else `~/.mcp/logs`
- `get_data_path()`: `MCP_DATA_PATH`, else `data` in the workspace
- `get_test_repos_path()`: `MCP_TEST_REPOS_PATH`, else `test_repos` in the workspace
- `get_python_executable()`: `MCP_PYTHON_PATH`, else the first Python found

The servers do not read `MCP_TEMP_PATH`, `MCP_LOG_PATH`, `MCP_DATA_PATH` or
`MCP_PYTHON_PATH`; the setup script does.

`translate_docker_path()` and `resolve_path()`, which no server code calls, translate
these Docker paths:

- `/app` and `/workspaces/Code-Index-MCP` → workspace root
- `/data` → data directory
- `/tmp/mcp-indexes` → `mcp-indexes` in the temp directory
- `/var/log/mcp-server` → log directory
- `/home/vscode/.claude` → `~/.claude`

## Setting Up a Checkout

```bash
git clone https://github.com/Consiliency/Code-Index-MCP.git
cd Code-Index-MCP

# Create the index, log, data and temp folders, and .mcp.json from its template
python scripts/setup_environment.py

# Replace an existing .mcp.json; the previous file is kept as a backup
python scripts/setup_environment.py --force

# Also write this machine's paths to .env.local (an existing file is kept)
python scripts/setup_environment.py --native

# Only show the current paths
python scripts/setup_environment.py --info
```

`.env.docker` and `.env.native` are tracked and hold no paths of your machine. Local
paths go in the ignored `.env.local`.

## MCP Does Not Find an Index

Run `mcp-index repository list -v`. Registered indexes are in `.mcp-index/` of each
repository; `MCP_INDEX_STORAGE_PATH` does not move them. See
[Local Index Storage](LOCAL_INDEX_STORAGE.md).
