# MCP Index Kit

Helper files for sharing a repository's code index through GitHub. Use them from
a Code-Index-MCP source checkout.

| Path | Purpose |
|---|---|
| `install.sh` | Adds `.mcp-index.json`, `.mcp-index-ignore` and a GitHub workflow to the current repository |
| `hooks/` | Optional Git hooks; see [Git hooks](../docs/GIT_HOOKS_DOCUMENTATION.md) |
| `templates/` | Example configuration and ignore file, and a script that downloads the published index |

## Install

```bash
git clone https://github.com/Consiliency/Code-Index-MCP.git
cd /path/to/your-repo
bash /path/to/Code-Index-MCP/mcp-index-kit/install.sh
```

To turn off the workflow it adds, set the repository variable the workflow reads:

```bash
gh variable set MCP_INDEX_ENABLED --body false
```

## Build an Index

The index commands come from the Code-Index-MCP package:

```bash
pip install index-it-mcp==1.6.0
mcp-index grammars prefetch

cd /path/to/your-repo
export SEMANTIC_SEARCH_ENABLED=false   # unless a semantic provider is configured
mcp-index repository register .
mcp-index repository sync
```

See [Getting Started](../docs/GETTING_STARTED.md) for settings, and
[Artifact Persistence](../docs/guides/artifact-persistence.md) for publishing
and restoring an index. An index contains the text of the indexed files, so
treat a published index like the source code.
