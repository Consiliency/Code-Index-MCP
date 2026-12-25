# Getting Started with Code-Index-MCP

This guide walks you through installing and using Code-Index-MCP to index and search your codebase.

> **Stable-surface release status**: This guide targets published `1.6.0`
> (2026-11-10 UTC): install it with `pip install index-it-mcp==1.6.0`. It runs on
> the `mcp` 2.x SDK (`mcp>=2.2,<2.4`) and installs in the same environment as
> PMCP 3.x; remove any `mcp<2` pin installed alongside it. Its delivered
> acceptance is partial: the signed image, the wheel, co-installs and PMCP
> prepare and offline passed; PMCP rehearsal and browser were not run.
> Published `1.5.1` caps `mcp<2` and stays installable for `mcp` 1.x
> environments. `1.2.0` (and its release candidates), `1.3.0`, `1.3.1`, `1.4.0`,
> `1.4.1` and `1.5.0` are yanked on PyPI because their `mcp` requirement has no
> upper bound and STDIO fails at import on `mcp` 2.x; the abandoned `2.x` line
> is yanked too.
> See [release preparation and acceptance](operations/v13-release.md).
> The [GA readiness checklist](validation/ga-readiness-checklist.md) retains
> the release gates and support limits; a stable identifier does not widen them.
> MCP STDIO is the primary LLM surface; FastAPI is secondary admin only.
> Install-surface and language/runtime support tiers are defined in
> [SUPPORT_MATRIX.md](SUPPORT_MATRIX.md); do not treat every install path or
> language row as equivalent support.
>
> Some behavior described here is newer than 1.6.0; see Unreleased in
> [CHANGELOG.md](../CHANGELOG.md).
>
> **Public alpha repository model**: one server can serve many unrelated
> repositories, with one registered worktree per git common directory. Only the
> tracked/default branch is indexed automatically. Indexed MCP results are
> authoritative only when readiness is `ready`; unavailable indexes return
> `index_unavailable` with `safe_fallback: "native_search"`.

## Prerequisites

- Python 3.14 or higher
- Git (for version control features)
- A code repository to index
- Optional, to restore a published index: `gh` CLI with access to the repository artifacts (`gh auth login`)

## Installation

### Option 1: Install from source (Recommended)

```bash
# Clone the repository
git clone https://github.com/ViperJuice/Code-Index-MCP.git
cd Code-Index-MCP

# Install locked project dependencies
uv sync --locked

# Prefetch tree-sitter grammars while network access is available
uv run mcp-index grammars prefetch

# Verify the canonical CLI entrypoint
uv run mcp-index --version
```

### Option 2: Build and install the local wheel

```bash
# From the repo root
uv run --extra dev python -m build --wheel
python -m pip install dist/index_it_mcp-1.6.0-py3-none-any.whl
# Or the published wheel: python -m pip install index-it-mcp==1.6.0
# Or the published release: python -m pip install index-it-mcp==1.5.1
index-it-mcp --version

# Prefetch tree-sitter grammars while network access is available (mandatory)
mcp-index grammars prefetch
```

### Tree-sitter grammar cache

tree-sitter-language-pack 1.20 downloads parser libraries on first use instead
of shipping them in its wheel, and sandboxed plugin workers never download.
Prefetching is therefore **mandatory**: without it every file whose plugin needs
a grammar fails with `grammar_unavailable`, and a reindex does not publish.
Prefetch once per install, and again after every language-pack upgrade. From the
next release after 1.6.0, the command first downloads the platform parser bundle
and checks its size and SHA-256 against the release pinned in treesitter-chunker
8, then extracts the grammars from it; it fails rather than use a bundle it
cannot verify:

```bash
mcp-index grammars prefetch                      # default cache root
mcp-index grammars prefetch --cache-dir /srv/ts  # explicit cache root
mcp-index grammars check                         # verify offline, no download
# Shared install (images, multi-user hosts, service accounts):
mcp-index grammars prefetch --export-libs /opt/tree-sitter-language-pack/libs
export TREE_SITTER_LANGUAGE_PACK_LIBS_DIR=/opt/tree-sitter-language-pack/libs
```

The cache root is `TREE_SITTER_LANGUAGE_PACK_CACHE_DIR`, else `$XDG_CACHE_HOME`,
else `~/.cache`; parser libraries land in
`<root>/tree-sitter-language-pack/v1.20.0/libs` (about 93 MB). When you prefetch
with `--cache-dir`, set `TREE_SITTER_LANGUAGE_PACK_CACHE_DIR` to the same path
for the service. The command refuses a cache folder if that folder or any folder
above it is group- or world-writable (mode 775 or 777); sticky folders above it,
such as `/tmp`, are fine. Remove that permission with `chmod go-w FOLDER` or
choose another folder. The pack only uses a cache directory owned by the running
user and not group- or other-writable; when the service runs as another user,
export the libraries with `--export-libs` and set
`TREE_SITTER_LANGUAGE_PACK_LIBS_DIR` instead. For offline hosts, prefetch on a
connected machine with the same package versions and copy the exported libraries
(or the user's cache root) across; both load read-only. On that host run
`mcp-index grammars check` first: if it reports `0 missing`, skip the prefetch,
which fails there if only the libraries were copied. The Linux wheels need glibc
2.34 or newer. See
[SUPPORT_MATRIX.md](SUPPORT_MATRIX.md#parser-stack-and-grammar-cache).

If a Windows checkout still hits path-length limits after you use the cleaned
source tree, note that tracked repo paths are capped by the 160-character tracked-path
limit and the release audit also checks wheel member depth. Use
`git config --global core.longpaths true` only as a fallback for unusually deep
clone locations or third-party tooling.

## Quick Start

### 1. Build Your Project Index

Register the repository and build its index from the committed files:

```bash
# Source install only: activate the checkout's environment so `mcp-index` is found
source /path/to/Code-Index-MCP/.venv/bin/activate

cd /path/to/your/project

# Optional: text search only, with no semantic work and no warning about it
export SEMANTIC_SEARCH_ENABLED=false

mcp-index repository register .
mcp-index repository sync

# Readiness should be `ready`
mcp-index repository list -v
```

If the repository publishes index artifacts, you can restore one instead of
building it. Use the registered name shown by `repository list`:

```bash
git fetch && mcp-index preflight   # is this checkout behind its remote or missing index files?
mcp-index artifact pull --latest --repository <name>

# Reconcile only your local changes after restore
mcp-index artifact sync --repository <name>
```

### 2. Start the MCP Server

```bash
# Start the primary MCP STDIO server used by LLM clients
mcp-index stdio

# Or start the secondary FastAPI admin/debug gateway on a less crowded port;
# it needs both settings. Replace the password: at least 8 characters, with three of
# upper case, lower case, digit, symbol
export JWT_SECRET_KEY="$(openssl rand -base64 32)"
export DEFAULT_ADMIN_PASSWORD='<strong-password>'
mcp-index serve --port 9123
```

The startup surfaces are:
- MCP STDIO on stdin/stdout for LLM client integration
- FastAPI admin/debug HTTP at `http://127.0.0.1:9123` when you start `mcp-index serve`

`mcp-index serve` is an admin/debug gateway, not the repo's MCP Streamable HTTP
transport.
`MCP_CLIENT_SECRET` is a local STDIO handshake guard for `mcp-index stdio`.
The FastAPI gateway uses separate admin/debug bearer token authentication, and
no remote MCP authorization is implemented while remote MCP transport remains
deferred.

### Same-Machine Multi-Repo Setup

If you work across multiple local repositories on one machine, register each
checkout and inspect readiness before starting work. Use one registered
worktree per git common directory; same-repo sibling worktrees and non-default
branch queries are outside the v3 indexed-routing contract:

```bash
export MCP_ALLOWED_ROOTS="/path/to/repo-a:/path/to/repo-b"  # use ; instead of : on Windows
mcp-index repository register /path/to/repo-a
mcp-index repository register /path/to/repo-b
mcp-index repository list -v
mcp-index artifact workspace-status
mcp-index artifact reconcile-workspace
```

Newly registered repos usually start with `artifact_health: missing` until you
restore local runtime files with `mcp-index artifact pull --latest` or build a
local index with `mcp-index repository sync`.
Use `mcp-index repository list -v` or the MCP `get_status` tool before trusting
indexed results. If `search_code` or `symbol_lookup` returns
`index_unavailable` with `safe_fallback: "native_search"`, use native search
while following the returned readiness remediation.

### 3. Search Your Code

The primary interface is the Model Context Protocol: your LLM (Claude Code,
Cursor, etc.) calls `search_code` and `symbol_lookup` as MCP tools. A FastAPI
admin surface is also available for manual debugging (see below).

For the current named-client posture, see
`docs/status/MCP_COMPATIBILITY_EVALUATION.md`. MCPEVAL's direct client proof is
the official Python SDK smoke over STDIO; other STDIO launchers are expected to
work only insofar as they honor that same MCP contract.

**Via MCP Protocol (primary):**

First, register the server in your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "code-index": {
      "command": "mcp-index",
      "args": ["stdio"],
      "cwd": "/path/to/your/project",
      "env": { "SEMANTIC_SEARCH_ENABLED": "false" }
    }
  }
}
```

Remove the `env` line once a semantic provider is configured.

Then the LLM (or any MCP client) invokes the indexer via tool calls. Example
JSON for a pattern/keyword search:

```json
{
  "tool": "search_code",
  "arguments": {
    "query": "def parse",
    "limit": 20,
    "semantic": false
  }
}
```

Example JSON for an exact-name symbol lookup:

```json
{
  "tool": "symbol_lookup",
  "arguments": {
    "symbol": "parse_file"
  }
}
```

Both tools accept an optional `repository` argument (a registered repo name or
an absolute path inside `MCP_ALLOWED_ROOTS`) to scope the query in a multi-repo
setup. See the multi-repo section above for registration.

If you set `MCP_CLIENT_SECRET`, clients must call the `handshake` tool first on
the local STDIO session. That local STDIO handshake guard does not replace the
gateway's admin/debug bearer token authentication, and no remote MCP
authorization is implemented while `mcp-index serve` remains a non-MCP admin
surface.

**Via REST API (admin/debug):**

The FastAPI gateway exposes the same operations as an HTTP admin surface for
diagnostics and scripts that cannot speak MCP. It is a secondary surface; use
the MCP tool calls above for normal LLM-driven workflows. See the
[API Reference in the README](../README.md#admin-rest-interface-secondary)
for endpoint details.

## Configuration

### Environment Variables

Set these in the server's environment, for example in the `env` block of
`.mcp.json`. A `.env` file is read from the root of a Code-Index-MCP source
checkout; do not rely on one in the project being indexed:

```env
# FastAPI admin gateway (`mcp-index serve`)
MCP_SERVER_HOST=127.0.0.1
MCP_SERVER_PORT=8765

# Index settings
MCP_WORKSPACE_ROOT=/path/to/your/project
MCP_MAX_FILE_SIZE_BYTES=10485760
```

### Ignore Patterns

Create `.mcp-index-ignore` to exclude files from indexing:

```
# Ignore patterns (gitignore syntax)
node_modules/
*.min.js
dist/
build/
.venv/
```

## Optional: Semantic Search

Semantic search needs Qdrant, an embedding provider and a chat model for chunk
summaries. It sends source code to the providers you configure. For Voyage AI
embeddings, set:

```env
SEMANTIC_SEARCH_ENABLED=true
SEMANTIC_DEFAULT_PROFILE=commercial_high
VOYAGE_API_KEY=your_api_key_here
OPENAI_API_KEY=your-openai-key
```

The wheel does not include the `commercial_high` profile. On a wheel install,
either leave out `SEMANTIC_DEFAULT_PROFILE` to use the built-in Voyage profile, or
set `MCP_PROFILES_PATH` to a copy of `code-index-mcp.profiles.yaml`.

Check the setup with `mcp-index index check-semantic`. See
[Enable Semantic Search](../README.md#-enable-semantic-search) for the local
option.

Get a free API key at [voyageai.com](https://www.voyageai.com/).

## CLI Commands Reference

```bash
# Index management
mcp-index index check-compatibility  # Check index compatibility

# Artifact sync (recommended)
mcp-index artifact pull --latest    # Download team index baseline
mcp-index artifact sync             # Reconcile local drift after restore
mcp-index artifact push --prepare-only  # Prepare an index for signing and publishing

# Repository
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository status     # Show repository info
mcp-index repository sync       # Build or update the index
mcp-index repository sync --force-full  # Rebuild it from scratch
mcp-index repository summarize REPO --max-seconds 7200  # Prefill semantic summaries in a window
```

To publish an index, follow
[Publication and Signing](guides/artifact-persistence.md#publication-and-signing).

## Troubleshooting

### Index not found

```bash
mcp-index repository list -v

# If the repository is not listed yet
mcp-index repository register .

export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository sync
```

### Artifact pull fails

Check GitHub authentication and repository remote:

```bash
gh auth status
git remote get-url origin
```

### Preflight warns that you are behind remote

```bash
git pull --rebase
mcp-index artifact sync
```

### Preflight warns that local runtime files are missing

```bash
mcp-index artifact pull --latest
```

### Server won't start

Check if the port is in use:
```bash
lsof -i :8765
```

### Slow indexing

For large repositories, build without semantic search first:
```bash
SEMANTIC_SEARCH_ENABLED=false mcp-index repository sync
```

## Next Steps

- Read the [full documentation](https://github.com/ViperJuice/Code-Index-MCP#readme)
- Configure [semantic search](https://github.com/ViperJuice/Code-Index-MCP#semantic-search-configuration)
- Set up [team sync](https://github.com/ViperJuice/Code-Index-MCP#github-actions-integration)

## Support

- **Issues**: [GitHub Issues](https://github.com/ViperJuice/Code-Index-MCP/issues)
- **Discussions**: [GitHub Discussions](https://github.com/ViperJuice/Code-Index-MCP/discussions)
