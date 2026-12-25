# Local Index Storage

Each registered repository keeps its index in `.mcp-index/` inside the
repository. Add that directory to `.gitignore`.

- Rebuilds write a new SQLite database under `.mcp-index/generations/` and switch
  to it only when it is complete.
- The repository registry records the active database. `.mcp-index/current.db` is
  not always the one in use. The registry is `~/.mcp/repository_registry.json`
  unless `MCP_REPO_REGISTRY` names another file.

```bash
# Build or update the index
export SEMANTIC_SEARCH_ENABLED=false   # unless a semantic provider is configured
mcp-index repository register .
mcp-index repository sync

# Check readiness
mcp-index repository list -v
```

To publish or restore an index through GitHub, see
[Artifact Persistence](guides/artifact-persistence.md).
