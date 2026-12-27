# Code-Index-MCP Troubleshooting Guide

## Common Issues and Solutions

### 1. MCP Server Returns No Results

**Symptoms:**
- Claude Code MCP tools return empty results or `index_unavailable`
- Direct SQL queries work but MCP doesn't

**Solutions:**

The repository may not be registered, or its index may not be ready:

```bash
# Is the repository registered and ready?
mcp-index repository list -v

# If not, register it and build its index
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository register .
mcp-index repository sync
```

### 2. Qdrant Lock Conflicts

**Symptoms:**
- Error: "Selected Qdrant file backend unavailable ... release its owning process"
- Semantic search not working
- Vector database initialization fails

**Solutions:**

#### A. Release the Local Store
Local vector files can be open in one process at a time. Stop the other process that
uses this index, then retry. Do not delete `.lock` files.

#### B. Use a Qdrant Server
```bash
# QDRANT_API_KEY must be set, for the server and for the client
export QDRANT_URL=http://localhost:6333
docker compose -f docker-compose.qdrant.yml up -d
```

#### C. Use Local Files
```bash
# Force file mode
export QDRANT_USE_SERVER=false
```

### 3. Index Out of Sync with Repository

**Symptoms:**
- Search results show outdated code
- Files that were deleted still appear in results
- New files not being found

**Solutions:**

#### A. Sync Index with Git
```bash
# Update the current repository's index from its committed files.
# If it refuses, commit or discard tracked edits first.
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository sync

# Or update every active repository that has auto-sync on
mcp-index repository sync --all
```

If the sync says that Git tracks files in `.mcp-index`, stop tracking them as described in
[Local Index Storage](LOCAL_INDEX_STORAGE.md#keep-the-index-out-of-git).

#### B. Rebuild from Scratch
```bash
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository sync --force-full
```

### 4. Performance Issues

**Symptoms:**
- Searches take > 1 second
- Indexing is very slow
- High memory usage

**Solutions:**

#### A. Use Simple Dispatcher
```bash
# BM25 text search only
export MCP_USE_SIMPLE_DISPATCHER=true
```
Semantic, fuzzy and filtered searches are then refused, and indexes are only read: the
STDIO server does not update them, and the `reindex` tool answers `reindex_unsupported`
and changes nothing. Update the index with `mcp-index repository sync`.
`MCP_ALLOWED_ROOTS` works as with the default dispatcher.

#### B. Disable Semantic Search
```bash
export SEMANTIC_SEARCH_ENABLED=false
```

#### C. Check Index Size
```bash
# Size of this repository's index
du -sh .mcp-index

# Consider excluding large generated files
echo "generated/" >> .mcp-index-ignore
```

### 5. Docker Issues

**Symptoms:**
- Can't connect to Qdrant server
- MCP server not accessible
- Container startup failures

**Solutions:**

#### A. Check Container Status
```bash
# Qdrant; QDRANT_API_KEY must be set for every command with this file
docker compose -f docker-compose.qdrant.yml ps
docker compose -f docker-compose.qdrant.yml logs qdrant

# MCP server
docker logs <container>
```

#### B. Recreate the Qdrant Container
```bash
docker compose -f docker-compose.qdrant.yml down
docker compose -f docker-compose.qdrant.yml up -d
```

#### C. Use Native Installation
```bash
# Install without Docker
uv sync --locked
```

### 6. Claude Code Integration Issues

**Symptoms:**
- Claude Code can't find MCP server
- Tools not appearing in Claude Code
- Connection timeouts

**Solutions:**

#### A. Check MCP Configuration
```bash
# Verify .mcp.json exists
cat .mcp.json

# Check server is running
ps aux | grep -E 'mcp-index stdio|mcp_server.cli stdio'
```

#### B. Restart Claude Code
1. Close Claude Code completely
2. Restart and wait for MCP discovery

#### C. Use Debug Mode
```bash
# Log the first 200 characters of each tool response to stderr
export MCP_DEBUG=1
```

### 7. Missing Language Support

**Symptoms:**
- Files of certain types not being indexed
- "No plugin for ..." errors

**Solutions:**

#### A. Check Supported Languages
See [SUPPORT_MATRIX.md](SUPPORT_MATRIX.md), or call the `list_plugins` MCP tool.

#### B. Verify Tree-Sitter Grammars
```bash
mcp-index grammars check

# Download missing grammars
mcp-index grammars prefetch
```

### 8. Git Integration Issues

**Symptoms:**
- Repository ID not found
- Index not linking to repository

**Solutions:**

#### A. Check Git Configuration
```bash
# The path must be a Git repository; no remote is needed
git rev-parse --git-common-dir

mcp-index repository register /path/to/repo
```

### 9. Windows Path-Length Fallback

The tracked repository tree is constrained to the 160-character tracked-path limit.
`scripts/repo_clean_audit.py --wheel-depth` reports wheel member depth.

If a Windows clone still fails because your checkout root or another tool adds
extra path depth, shorten the clone location first. Use
`git config --global core.longpaths true` only as a fallback after the repo
tree is clean.

## Environment Variables Reference

| Variable | Default | Description |
|----------|---------|-------------|
| `MCP_USE_SIMPLE_DISPATCHER` | `false` | BM25-only dispatcher for the STDIO server and Python client; it only reads indexes, so update them with `mcp-index repository sync` |
| `SEMANTIC_SEARCH_ENABLED` | `true` | Set `false` to skip semantic work |
| `MCP_DEBUG` | `0` | Log the first 200 characters of each tool response, which can include source code, to stderr (1 = enabled) |
| `QDRANT_USE_SERVER` | `true` | Use the server at `QDRANT_URL`; `false` forces local files |
| `QDRANT_URL` | None | Qdrant server URL. Without it, the index keeps vectors in local files |
| `QDRANT_API_KEY` | None | Required for server-mode Qdrant; must match the server's `QDRANT__SERVICE__API_KEY`. Without it, clients refuse to connect (`qdrant_api_key_missing`); an HTTP 401 from the Qdrant probe means it is wrong |
| `QDRANT_REQUIRE_API_KEY` | `true` | Set `false` only for a disposable, unauthenticated test server. Never use it as a rollback; see `docs/operations/qdrant-authentication.md` |
| `VOYAGE_API_KEY` | None | API key for Voyage embeddings; not used with an OpenAI-compatible endpoint |

## Debug Commands

```bash
# Registration, readiness and remediation for every repository
mcp-index repository list -v

# Details for the current repository
mcp-index repository status

# Semantic provider and Qdrant checks
mcp-index index check-semantic
```

## Getting Help

1. **Check Logs**: Always check stderr output for detailed error messages
2. **Enable Debug Mode**: `export MCP_DEBUG=1`
3. **GitHub Issues**: Report bugs at https://github.com/Consiliency/Code-Index-MCP/issues
4. **Documentation**: See `/docs` directory for detailed guides

## Quick Fixes Checklist

- [ ] Is the repository registered and ready? (`mcp-index repository list -v`)
- [ ] Does another process use the same local vector files?
- [ ] Is BM25-only search enough? (`export MCP_USE_SIMPLE_DISPATCHER=true`)
- [ ] Is the repository synced? (`mcp-index repository sync`)
- [ ] Are large files excluded? (`.mcp-index-ignore`)
- [ ] Is debug mode helpful? (`export MCP_DEBUG=1`)
