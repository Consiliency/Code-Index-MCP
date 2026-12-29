# Local Index Storage

Each registered repository keeps its index in `.mcp-index/` inside the
repository. It contains your source text.

- Rebuilds write a new SQLite database under `.mcp-index/generations/` and switch
  to it only when it is complete.
- The repository registry records the active database. `.mcp-index/current.db` is
  not always the one in use. The registry is `~/.mcp/repository_registry.json`
  unless `MCP_REPO_REGISTRY` names another file.

```bash
# Build or update the index
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository register .
mcp-index repository sync

# Check readiness
mcp-index repository list -v
```

## Keep the Index out of Git

The folder gets its own `.gitignore` that covers everything in it, and an existing folder
gets it at the next sync. A `.gitignore` that is already in the folder is kept. The
`.gitignore` of your repository is not changed.

Files that Git already tracks stay tracked, and a sync can refuse to run when they change.
`mcp-index repository register`, `mcp-index repository sync` and `mcp-index preflight`
say so. To stop tracking them:

```bash
git rm -r --cached .mcp-index   # in a sparse checkout, add --sparse
git commit -m "Stop tracking the local code index"
```

The files stay on disk in this checkout only. Other clones lose them when they pull the
commit, and build their index with the next sync.

## Share an Index

To publish or restore an index through GitHub, see
[Artifact Persistence](guides/artifact-persistence.md).
