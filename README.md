# Code-Index-MCP

**Give your AI coding assistant instant, precise search across your whole codebase — so it finds the exact code it needs in milliseconds instead of burning time and tokens reading whole files.**

Code-Index-MCP is a fast, **local-first** search index for your code. It plugs into Claude Code and other AI assistants (through the Model Context Protocol, "MCP") and lets them look up any symbol or search any text in your repository almost instantly. With text search, your code never leaves your machine.

> **New to Code-Index-MCP?** Start with the [Getting Started Guide](docs/GETTING_STARTED.md).
>
> **Status:** v1.6.0 stable surface published — MCP tools (`search_code`, `symbol_lookup`) are the primary interface; a FastAPI admin gateway is available for diagnostics.

> **Stable-surface release status**: This guide targets published `1.6.0`
> (GitHub release, PyPI and signed GHCR digest, 2026-11-10 UTC). Install it with
> `pip install index-it-mcp==1.6.0`. It runs on the `mcp` 2.x SDK
> (`mcp>=2.2,<2.4`) and installs in the same environment as PMCP 3.x. Remove any
> `mcp<2` pin installed alongside it: it makes the install unresolvable. Its
> delivered acceptance is partial: the signed image, the wheel with and without
> lock constraints, co-installs with PMCP 3.x and phase-loop-runtime, and PMCP
> prepare and offline passed; PMCP rehearsal and browser were not run.
> Published `1.5.1` caps `mcp<2` and stays installable for environments that
> must stay on `mcp` 1.x. Every other earlier release is yanked on PyPI:
> `1.2.0` (and its release candidates), `1.3.0`, `1.3.1`, `1.4.0`, `1.4.1`
> (2026-10-13) and `1.5.0`, whose `mcp` requirement has no upper bound so that
> `mcp` 2.x makes their `index-it-mcp stdio` fail at import, and the abandoned
> `2.14.x`/`2.15.0a1` line.
> MCP STDIO is primary; FastAPI is secondary admin only.
> See [release preparation and acceptance](docs/operations/v13-release.md).
> Deployment and fleet rollout remain separate gates.
>
> Some behavior described here is newer than 1.6.0; see Unreleased in
> [CHANGELOG.md](CHANGELOG.md).

## Project Status
**Version**: 1.6.0 (published 2026-11-10 UTC; delivered acceptance partial: wheel, image, co-installs and PMCP prepare/offline passed, PMCP rehearsal/browser not run, see [release acceptance](docs/operations/v13-release.md); not deployed)
**Python distribution**: `index-it-mcp`
**Container image**: `ghcr.io/consiliency/code-index-mcp`
**Primary surface**: MCP tools (`search_code`, `symbol_lookup`) via the STDIO runner when repository readiness is `ready`
**Secondary surface**: FastAPI admin REST gateway for diagnostics and scripting — see "Admin REST Interface (secondary)" below
**Core features**: local indexing, symbol/text search, registry-based language coverage; see [docs/SUPPORT_MATRIX.md](docs/SUPPORT_MATRIX.md)
**Optional features**: semantic search (requires Voyage AI or a local vLLM endpoint), index sync through GitHub Releases
**Performance**: sub-100ms symbol lookup on indexed repos (benchmarked on this codebase; results vary by repo size and language mix)
**GA decision**: see [docs/validation/ga-final-decision.md](docs/validation/ga-final-decision.md); the decision recorded on 2026-04-25 was `ship GA`; install-surface claims are bounded by [docs/status/public-package-identity.md](docs/status/public-package-identity.md).
**GA readiness contract**: see [docs/validation/ga-readiness-checklist.md](docs/validation/ga-readiness-checklist.md) for the release boundary, support-tier labels, evidence ownership, and rollback expectations frozen for that decision (historical, 2026-04-18).
**Release dispatch**: the historical governance record names this boundary `GADISP`; the current workflow implements it as a separate `publish` mode restricted to protected `main`.
**Repository model**: one server can serve many unrelated repositories, with one registered worktree per git common directory. Only the tracked/default branch is indexed automatically. Indexed MCP results are authoritative only when readiness is `ready`; unavailable indexes return `index_unavailable` with `safe_fallback: "native_search"`.

`MCP_CLIENT_SECRET` is a local STDIO handshake guard for `mcp-index stdio`.
The FastAPI gateway uses separate admin/debug bearer token authentication, and
no remote MCP authorization is implemented while remote MCP transport remains
deferred.

## Why it exists

When an AI assistant works in a large codebase, it often reads big chunks of files just to find what it needs. That's slow, and every file it reads costs tokens (money). Code-Index-MCP builds a local index so the assistant can jump straight to the right function, class, or line — **cutting token cost and making answers faster and more accurate**.

## Who it's for

Developers and teams using AI coding assistants on real, sizable codebases who want **faster, cheaper, more accurate** results — and who want to choose what, if anything, leaves their machine (see [Privacy](#-privacy--github-artifact-sync)).

## What you get

- **⚡ Instant lookups** — sub-100ms symbol lookup on indexed repos.
- **🔒 Local-first & private** — text indexing and search run on your machine and send nothing to a cloud.
- **💸 Lower token cost** — the assistant *searches* instead of reading whole files.
- **🧠 Semantic search (optional)** — natural-language code search via embeddings.
- **🌐 Many languages, many repos** — one server can index multiple repositories with mixed languages.
- **🔌 Plugin-based & extensible** — add language support without touching the core.

## 🎯 Key Features

- **🚀 Local-First Architecture**: All indexing happens locally for speed and privacy
- **📂 Local Index Storage**: Each registered repository keeps its index in its own `.mcp-index/` directory
- **🔌 Plugin-Based Design**: Easily extensible with language-specific plugins
- **🔍 Language support**: Tiered language/runtime support is documented in [docs/SUPPORT_MATRIX.md](docs/SUPPORT_MATRIX.md)
- **⚡ Automatic Updates**: The index of a registered repository follows its commits
- **🧠 Semantic Search**: AI-powered code search with Voyage AI or local (vLLM) embeddings
- **📊 Rich Code Intelligence**: Symbol resolution, type inference, dependency tracking
- **🚀 Enhanced Performance**: Sub-100ms queries with timeout protection and BM25 bypass
- **🔄 Git Synchronization**: Automatic index updates tracking repository changes
- **📦 Portable Index Management**: Index sharing through signed GitHub Release assets
- **🎯 Smart Result Reranking**: Multi-strategy reranking for improved relevance
- **🎯 Query-Intent Routing**: Symbol-pattern queries (`class Foo`, `def bar`, CamelCase) bypass BM25 and hit the symbols table directly for sub-5ms lookups
- **🔒 Security-Aware Export**: Automatic filtering of sensitive files from shared indexes
- **🔍 Hybrid Search**: BM25 + fuzzy search with configurable weights (FastAPI gateway)
- **🔐 Filtered Local Indexes**: Default secret-file exclusions apply to lexical and semantic indexing
- **🚫 Ignore Rules**: .gitignore and .mcp-index-ignore filter indexing and export; patterns are not a secret scanner
- **🌐 Multi-Language Indexing**: Index entire repositories with mixed languages

## 🏗️ Architecture

The Code-Index-MCP follows a modular, plugin-based architecture designed for extensibility and performance:

### System Layers

1. **🌐 System Context (Level 1)**
   - Developer interacts with Claude Code or other LLMs
   - MCP protocol provides standardized tool interface
   - Local-first processing with optional cloud features
   - Performance target: <100ms symbol lookup

2. **📦 Container Architecture (Level 2)**
   ```
   ┌─────────────────┐     ┌──────────────┐     ┌─────────────┐
   │   MCP server    │────▶│  Dispatcher  │────▶│   Plugins   │
   │ (STDIO, FastAPI)│     │              │     │ (Language)  │
   └─────────────────┘     └──────────────┘     └─────────────┘
          │                        │                     │
          ▼                        ▼                     ▼
   ┌─────────────────┐     ┌──────────────┐     ┌─────────────┐
   │  Local Index    │     │ File Watcher │     │  Embedding  │
   │  (SQLite+FTS5)  │     │  (Watchdog)  │     │   Service   │
   └─────────────────┘     └──────────────┘     └─────────────┘
   ```

3. **🔧 Component Details (Level 3)**
   - **Gateway Controller**: RESTful API endpoints
   - **Dispatcher Core**: Plugin routing and lifecycle
   - **Plugin Base**: Standard interface for all plugins
   - **Language Plugins**: Specialized parsers and analyzers
   - **Index Manager**: SQLite with FTS5 for fast searches
   - **Watcher Service**: Real-time file monitoring

## 🔐 Security

Code-Index-MCP implements defense-in-depth security hardening (Phase 15):

- **Plugin Sandboxing**: Plugins run in separate worker processes with capability checks in Python. This is not an OS sandbox; use only plugins you trust. See [docs/security/sandbox.md](docs/security/sandbox.md).
- **Artifact Attestation**: Enforced publication requires GitHub-signed custom metadata digest attestations, verified at download. These are not SLSA build provenance. See [docs/security/attestation.md](docs/security/attestation.md).
- **Path Traversal Guard**: When `MCP_ALLOWED_ROOTS` is set, search, symbol and graph answers leave out files outside it, and paths outside it are refused. See [docs/security/path-guard.md](docs/security/path-guard.md).
- **Token Validation**: When `GITHUB_TOKEN` is set, the FastAPI gateway checks it at startup. A classic token needs the scope `repo`; with other scopes only, the gateway does not start. The permissions of fine-grained and app tokens cannot be read, so it warns and starts, unless `MCP_REQUIRE_TOKEN_SCOPES=1`. See [docs/security/token-scopes.md](docs/security/token-scopes.md).
- **Metrics Authentication**: The `/metrics` endpoint requires bearer token authentication.

`MCP_CLIENT_SECRET` is a local STDIO handshake guard only. It is not the
gateway's admin/debug bearer token authentication, and no remote MCP
authorization is implemented while the repository continues to defer remote
MCP transport.

For deployment, preflight and rollback, see the [deployment runbook](docs/operations/deployment-runbook.md). The [user action runbook](docs/operations/user-action-runbook.md) is a historical record of the phases that built this.

## 📁 Project Structure

The project follows a clean, organized structure. See [docs/PROJECT_STRUCTURE.md](docs/PROJECT_STRUCTURE.md) for detailed layout.

Key directories:
- `mcp_server/` - Core MCP server implementation
- `scripts/` - Development and utility scripts
- `tests/` - Comprehensive test suite with fixtures
- `docs/` - Documentation and guides
- `architecture/` - System design and diagrams
- `docker/` - Docker configurations and compose files
- `mcp-index-kit/` - Shared MCP indexing toolkit and examples
- `docs/status/` - Durable evidence notes kept under version control

## 🛠️ Language Support

The current stable-surface support contract is centralized in [docs/SUPPORT_MATRIX.md](docs/SUPPORT_MATRIX.md).
It distinguishes specialized plugins, generic Tree-sitter registry coverage,
default sandbox support, optional extras, semantic/rerank setup, and known
alpha limitations. Do not assume every registry language has the same symbol
quality or default sandbox behavior.

## 🚀 Quick Start

Supported install paths are the digest-pinned container image published with
the `v1.6.0` GitHub release, native Python/STDIO with `uv sync --locked`, and a
published `index-it-mcp==1.6.0` wheel from PyPI, or a locally built wheel. The
signed `v1.6.0` image and the PyPI wheel passed delivered acceptance. The
`ghcr.io/consiliency/code-index-mcp:local-smoke` image remains an optional dev
path built from this checkout with `make release-smoke-container`.
Language coverage is bounded by [docs/SUPPORT_MATRIX.md](docs/SUPPORT_MATRIX.md),
GA-hardening evidence ownership is recorded in the historical checklist
[docs/validation/ga-readiness-checklist.md](docs/validation/ga-readiness-checklist.md),
and rollback procedures live in
[docs/operations/deployment-runbook.md](docs/operations/deployment-runbook.md).
Do not treat this release surface as a universal language support
claim; row-level support tiers still live in the support matrix.

### 🎯 Automatic Setup for Claude Code/Desktop (Recommended)
```bash
# Auto-configures MCP for your environment
./scripts/setup-mcp-json.sh

# Or interactive mode
./scripts/setup-mcp-json.sh --interactive
```

This automatically detects your environment and creates the appropriate `.mcp.json` configuration.
Docker templates use the published image; set `MCP_DOCKER_IMAGE` to use another one.
They start the server without a registered repository. For Docker, use the
installer below instead: its launcher also sets up the repository registry.

### 🐳 Docker Setup

The installer targets `v1.6.0` and resolves its `image-reference.txt` release
asset to a signed GHCR digest. Version and `latest` image tags are not updated;
the installer's `latest` option selects the latest GitHub release, then pins
that release's digest. A missing release asset is an error, never a tag fallback.
The `local-smoke` tag remains an optional dev image you can build from this
checkout with `make release-smoke-container`.

#### Option 1: Basic Search (No API Keys) - 2 Minutes
```bash
# Installs a `mcp-index` launcher for the published, signed image reference.
# Run it in your project: it also writes .mcp.json there, replacing an existing one.
cd /path/to/your/repo
curl -fsSLO https://raw.githubusercontent.com/Consiliency/Code-Index-MCP/main/scripts/install-mcp-docker.sh
bash install-mcp-docker.sh

# Register the repository and build its index
mcp-index setup
mcp-index repository sync

# Start the MCP server
mcp-index stdio
```

A plain `docker run` has no registered repository, so its searches return
`index_unavailable`. The [Docker guide](docs/DOCKER_GUIDE.md) explains what the
launcher sets.

#### Option 2: AI-Powered Search

The Docker launcher runs keyword search only. For semantic search, use a native
install and follow [Enable Semantic Search](#-enable-semantic-search).

### 💻 Environment-Specific Setup

#### 🪟 Windows (Native)
```powershell
# PowerShell
.\scripts\setup-mcp-json.ps1

# Or run the digest-pinning Docker installer in your project
iwr -useb https://raw.githubusercontent.com/Consiliency/Code-Index-MCP/main/scripts/install-mcp-docker.ps1 | iex
```

#### 🍎 macOS
```bash
# Install Docker Desktop or use Homebrew
brew install --cask docker

# Run setup
./scripts/setup-mcp-json.sh
```

#### 🐧 Linux
```bash
# Install Docker (no Desktop needed)
curl -fsSL https://get.docker.com | sh

# Run setup
./scripts/setup-mcp-json.sh
```

#### 🔄 WSL2 (Windows Subsystem for Linux)
```bash
# With Docker Desktop integration
./scripts/setup-mcp-json.sh  # Auto-detects WSL+Docker

# Without Docker Desktop
cp .mcp.json.templates/native.json .mcp.json
uv sync --locked
```

#### 📦 Nested Containers (Dev Containers)
```bash
# For VS Code/Cursor dev containers
# Use native Python (already in container)
cp .mcp.json.templates/native.json .mcp.json
```

### Windows Path-Length Fallback

Tracked repository paths are kept at or below the 160-character tracked-path
limit, and the REPOCLEAN audit also checks wheel-content path depth for
installed `site-packages` members. If a Windows checkout still hits a
path-length edge because of a deeply nested clone location or third-party
tooling, use `git config --global core.longpaths true` as a fallback rather
than as the primary mitigation.

### 📋 MCP.json Configuration Examples

The setup script creates the appropriate `.mcp.json` for your environment. Manual examples:

#### Native Python (Dev Container/Local)
```json
{
  "mcpServers": {
    "code-index-native": {
      "command": "mcp-index",
      "args": ["stdio"],
      "cwd": "${workspace}"
    }
  }
}
```

`${workspace}` is your project folder. Claude Code does not set it: run
`export workspace="$PWD"` before you start the client, or write the path.

#### Docker (Windows/Mac/Linux)
Install the launcher from [Docker Setup](#-docker-setup) first.
```json
{
  "mcpServers": {
    "code-index-docker": {
      "command": "mcp-index",
      "args": ["stdio"]
    }
  }
}
```

#### Claude Code CLI
```bash
claude mcp add code-index-mcp -e SEMANTIC_SEARCH_ENABLED=false -- mcp-index stdio
```
Repeat `-e` for each other setting the server needs.

### Release Smoke

```bash
make release-smoke
make release-smoke-container
```

## Using Against Many Repos

Index many unrelated repositories from a single running server instance.

**Prerequisites**: set `MCP_ALLOWED_ROOTS` to an OS-path-separator-separated list of absolute directory paths (`:` on Unix, `;` on Windows) before starting the server. Tools accept paths only inside them, and answers leave out files outside them:

```bash
export MCP_ALLOWED_ROOTS=/abs/a:/abs/b
```

**Start the server** (with secrets via `op run` or plain `mcp-index stdio`):

```bash
op run --env-file=.mcp.env -- mcp-index stdio
```

**Register each repo** — register one worktree per git common directory. The
stable `repo_id` comes from Tier 1 `git rev-parse --git-common-dir`, so sibling
worktrees of the same repository share identity and are not independently
indexed in v3:

```bash
mcp-index repository register /abs/a
mcp-index repository register /abs/b
```

**Scope queries per repo** — pass `repository=<name>` (registered name or path) to `search_code` / `symbol_lookup`:

```
search_code(query="def parse", repository="my-repo")
symbol_lookup(symbol="Parser", repository="my-repo")
```

**Python client (beta local API)**: for local scripts and applications on the
same machine as the registered repo, use `mcp_server.client` instead of
starting STDIO or calling FastAPI. MCP tools remain the preferred LLM surface.

```python
from mcp_server.client import open_client
from mcp_server.client_types import ClientSearchOptions

with open_client(workspace_root="/path/to/repo") as client:
    result = client.search_code(
        ClientSearchOptions(
            query="TODO",
            source_type="friction",
            friction_categories=("todo",),
            include_source_metadata=True,
        )
    )
    if result.index_unavailable:
        print(result.index_unavailable.safe_fallback)
    else:
        print(result.results[0].file)
```

The supported Python client surface is local-only: `search_code`,
`symbol_lookup`, `reindex`, and `get_status` share the same readiness-aware
service as the MCP `search_code` tool. It is a local programmatic API, not a
remote service client.

Friction pattern metadata is available as an additive filter on `search_code`.
Use `source_type="friction"` with optional `friction_categories=["todo",
"fixme", "hack", "workaround", "wish", "extraction_hint"]`. Set
`include_source_metadata=true` to attach the stored
`search_source_metadata.v1` envelope to returned results. Ordinary unfiltered
lexical calls keep the legacy result shape; invalid friction categories return
a metadata-only validation error instead of a silent empty result.

Historical GitHub issue context uses the same metadata envelope and search
surface. Run `mcp-index history ingest --repo owner/repo` to ingest
metadata-only issue documents, then filter them with `source_type="history"`
plus optional `history_labels=["reflection"]` or
`history_repos=["owner/repo"]`. The HISTORY contract is fixture-backed in
tests, requires no live GitHub credentials, and does not persist raw issue
bodies by default.

**Index tracking**: each repo's tracked/default branch is followed by
`MultiRepositoryWatcher` (`RefPoller` every 30 s). Same-repo multiple worktrees
and non-default branch queries are unsupported in v3 routing: they return
`index_unavailable` with `safe_fallback: "native_search"` and readiness
remediation instead of reusing another checkout's index. Check `get_status` or
`mcp-index repository list -v` and trust indexed MCP results only when readiness
is `ready`.

**Path sandbox**: tools `search_code`, `symbol_lookup`, `summarize_sample`, `write_summaries`, and `reindex` reject paths outside `MCP_ALLOWED_ROOTS` with error code `path_outside_allowed_roots`. A registered repository can still be selected by name or ID, but `search_code`, `symbol_lookup` and `summarize_sample` leave out its files outside the roots. `reindex` and `write_summaries` work on such a repository, and `write_summaries` sends its text to the summary provider. Searches read more hits and are slower while the variable is set; see [the path guard](docs/security/path-guard.md).

**Options:**
- Register with `mcp-index repository register <path> --no-auto-sync` to skip background indexing, then run `mcp-index repository sync` or call the `reindex` MCP tool yourself (recommended for very large repos).
- `{"enabled": false}` in a repository's `.mcp-index.json` turns indexing off for that repository. The watcher, `mcp-index repository sync --all` and the workspace commands skip it, and `mcp-index repository sync` and the `reindex` tool refuse with a message that names the file. `mcp-index repository status` and `list` show the setting. An existing index is kept and is searchable while its readiness is `ready`. To stop serving it, run `mcp-index repository unregister <name>`.
- After a full reindex or code changes, call the `reindex` MCP tool to rebuild the index on demand.

**Semantic profiles:** for semantic (vector) search, a source checkout loads its own `code-index-mcp.profiles.yaml`, so there is no need to copy it to each repo. The wheel does not contain this file: set `MCP_PROFILES_PATH=/abs/path/to/your-profiles.yaml` in the server environment, which also selects a custom profile file. To override individual endpoint URLs without editing the YAML, use the env vars referenced in the file (`SEMANTIC_EMBEDDING_BASE_URL`, `SEMANTIC_ENRICHMENT_BASE_URL`).

### ⚡ Enable Semantic Search

Text (BM25) search needs no provider. Semantic search is also on by default. If its provider is missing or fails, `mcp-index repository sync` still publishes the text index and warns that semantic search is not ready. It exits 0 unless strict mode is on (`SEMANTIC_STRICT_MODE=true`). To skip semantic work, set:
```bash
export SEMANTIC_SEARCH_ENABLED=false
```
To use vector (semantic) search, choose one path. Both need Qdrant; see [Easy Semantic Setup](#easy-semantic-setup-docker-first).

Both options use profiles from `code-index-mcp.profiles.yaml`. A source checkout
finds that file by itself. On a wheel install, first set `MCP_PROFILES_PATH` to a
copy of it; without the file, `commercial_high` is an error.

**Option A — Voyage AI (recommended):**
```bash
export SEMANTIC_DEFAULT_PROFILE=commercial_high
export VOYAGE_API_KEY=your-key   # embeddings; free tier available at voyageai.com
export OPENAI_API_KEY=your-openai-key   # chunk summaries
```

**Option B — Local OSS (Qwen3-Embedding-8B via vLLM, no paid API key):**
```bash
# The default profile, oss_high
export SEMANTIC_EMBEDDING_BASE_URL=http://localhost:8000/v1
# Chunk summaries need an OpenAI-compatible chat endpoint as well
export SEMANTIC_ENRICHMENT_BASE_URL=http://localhost:8002/v1
# Only needed if your server checks keys, or its address is not local or private:
# export OPENAI_API_KEY=your-key
# Start vLLM (requires ~20GB VRAM or shared CPU with --dtype float32):
docker run -p 8000:8000 vllm/vllm-openai --model Qwen/Qwen3-Embedding-8B
```

Check either one with `mcp-index index check-semantic`.

Both profiles and their collection names are defined in `code-index-mcp.profiles.yaml` and can be customized.

`code-index-mcp.profiles.yaml` is a repo-shipped profile filename, not a pip
install target.

### Costs & Optional Features

The documented container package is `ghcr.io/consiliency/code-index-mcp`.
BM25 code search works without provider credentials. Semantic search, reranking,
artifact sync, and monitoring depend on extras, environment variables, and
service configuration. See [docs/SUPPORT_MATRIX.md](docs/SUPPORT_MATRIX.md)
for language/runtime support details.

## 🚀 Quickstart (Python)

### Prerequisites
- Python 3.14+
- Git

### Installation

#### Option 1: Use the repo-owned source install (Recommended)
```bash
# Clone the repository
git clone https://github.com/Consiliency/Code-Index-MCP.git
cd Code-Index-MCP

# Install locked project dependencies
uv sync --locked

# Prefetch tree-sitter grammars (language-pack 1.20 downloads them on first use)
uv run mcp-index grammars prefetch

# Verify the canonical CLI entrypoint
uv run mcp-index --version
```

#### Option 2: Build the local wheel
```bash
# From the repo root
uv run --extra dev python -m build --wheel
python -m pip install dist/index_it_mcp-1.6.0-py3-none-any.whl
index-it-mcp --version

# Prefetch tree-sitter grammars (files that need a missing grammar are not indexed)
mcp-index grammars prefetch
```

The canonical Python distribution remains `index-it-mcp`. Published `1.6.0` is
on PyPI: install it with `pip install index-it-mcp==1.6.0`. Published `1.5.1`
caps `mcp` below 2 and stays installable for environments that must stay on
`mcp` 1.x, but it cannot share an environment with PMCP 3.x. `1.2.0` (and its
release candidates), `1.3.0`, `1.3.1`, `1.4.0`, `1.4.1` and `1.5.0` are yanked:
their `mcp` requirement has no upper bound, and `mcp` 2.x cannot start their
STDIO server. The abandoned `2.14.x`/`2.15.0a1` line is yanked too (see
[docs/operations/v13-release.md](docs/operations/v13-release.md)).

`1.6.0`, source installs and wheels built from `main` require `mcp>=2.2,<2.4`
(the `mcp` 2.x SDK), so they install in the same environment as PMCP 3.x.
Remove any `mcp<2` pin installed alongside them: it makes the install
unresolvable. See
[docs/SUPPORT_MATRIX.md](docs/SUPPORT_MATRIX.md).

### Quick Start After Installation

```bash
# Source install only: activate the checkout's environment so `mcp-index` is found
source /path/to/Code-Index-MCP/.venv/bin/activate

cd /path/to/your/repo

# Optional: text search only, with no semantic work and no warning about it
export SEMANTIC_SEARCH_ENABLED=false

# Register the repository and build its index from the committed files.
# Published 1.6.0: first keep the index out of Git, see docs/GETTING_STARTED.md
mcp-index repository register .
mcp-index repository sync

# Or, if the repository publishes index artifacts, restore one instead of building
gh auth login
git fetch && mcp-index preflight   # is this checkout behind its remote?
mcp-index artifact pull --latest --repository <name>
mcp-index artifact sync --repository <name>

# Check readiness; the index lives in .mcp-index/ inside the repository
mcp-index repository list -v

# Start the MCP STDIO runner (primary surface used by LLMs via .mcp.json)
mcp-index stdio

# Or start the FastAPI admin REST gateway (secondary, for diagnostics only;
# this is not the repo's MCP Streamable HTTP transport); it needs both settings.
# Replace the password: at least 8 characters, with three of upper case, lower case, digit, symbol
export JWT_SECRET_KEY="$(openssl rand -base64 32)"
export DEFAULT_ADMIN_PASSWORD='<strong-password>'
mcp-index serve
mcp-index serve --port 9123   # alternate port
```

From an LLM (Claude Code, Cursor, …) register the STDIO runner in
`.mcp.json` and invoke the indexer as MCP tool calls. The two primary tools
are `search_code` (keyword / fuzzy / semantic search) and
`symbol_lookup` (exact class/function lookup, <100 ms). Call `get_status` to
confirm repository readiness is `ready`, or handle a query response with
`code: "index_unavailable"` and `safe_fallback: "native_search"` by using native
search while following the returned remediation, such as `reindex`:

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

```json
{
  "tool": "symbol_lookup",
  "arguments": {
    "symbol": "parse_file"
  }
}
```

Both tools accept an optional `"repository"` argument (registered repo name or
an absolute path inside `MCP_ALLOWED_ROOTS`) for multi-repo scoping. See the
"Using Against Many Repos" section above. A ready index with no matches returns
ordinary no-match payloads (`results: []` for `search_code` or
`result: "not_found"` for `symbol_lookup`) with readiness metadata; unavailable
indexes return `index_unavailable` instead.

The STDIO `tools/list` surface is deterministic and now advertises richer MCP
metadata for every public tool: stable `title` values, explicit JSON Schema
input contracts (`required`, defaults, and `additionalProperties` posture),
annotations for read-only versus mutating behavior, and implementation-owned
`outputSchema` drafts. The STDIO `tools/call` surface now returns SDK-native
`CallToolResult` objects with object-shaped `structuredContent`, preserved JSON
text fallback content in `content` for older clients, and `isError` on refusal
and error branches. Legacy array-like payloads such as plain lexical search
hits are wrapped under `structuredContent.results`, while readiness failures
still carry `index_unavailable` with `safe_fallback: "native_search"` where
that contract already applied.

`reindex` and `write_summaries` also support task-augmented execution through
this repository's own MCP tasks runtime, on connections that negotiated protocol
`2025-11-25` or older; newer connections run the call synchronously. Both tools advertise
`execution.taskSupport = "optional"`, so clients can either keep the current
synchronous path or include a `task` object in `tools/call` and then use
`tasks/get`, `tasks/list`, `tasks/result`, and `tasks/cancel` for progress,
terminal payload retrieval, and best-effort cancellation. Readiness refusals,
path sandbox failures, conflicting scope errors, and
summarizer-unavailable preflights still fail synchronously before any task is created.
Whole-repository generation rebuilds, including readiness recovery, require the
synchronous path. A task request for that scope returns `task_scope_unsupported`
without mutation; it never silently runs a long synchronous rebuild instead.

Current verified MCP client posture is summarized in the
[MCP compatibility matrix](docs/status/MCP_COMPATIBILITY_EVALUATION.md). The
phase-owned direct smoke is the official Python SDK over STDIO; Claude Code and
other STDIO launchers are documented against that same server contract, while
remote Streamable HTTP MCP remains deferred.

### 🔧 Configuration

Set these in the server's environment, for example in the `env` block of
`.mcp.json`. A `.env` file is read from the root of the Code-Index-MCP source
checkout; do not rely on one in the repository being indexed:

```env
# Semantic profile setup (see "Enable Semantic Search")
VOYAGE_API_KEY=your_api_key_here
# Server-mode Qdrant: QDRANT_URL plus QDRANT_API_KEY, which must match the server's
# QDRANT__SERVICE__API_KEY. Server-mode clients refuse to connect without a key
# (docs/operations/qdrant-authentication.md).
# QDRANT_URL=http://localhost:6333
# QDRANT_API_KEY=inject-from-your-secret-manager

# FastAPI admin gateway (`mcp-index serve`)
MCP_SERVER_HOST=127.0.0.1
MCP_SERVER_PORT=8765

# Workspace settings
MCP_WORKSPACE_ROOT=/path/to/your/repo
MCP_MAX_FILE_SIZE_BYTES=10485760  # 10 MiB; larger files are skipped
```

An artifact carries the full lexical baseline, and vectors only for the
semantic profile it was built with. The shipped profiles are:

- `commercial_high` using `voyage-code-3`
- `oss_high` using `Qwen/Qwen3-Embedding-8B`

Each profile uses its own Qdrant collection.

**Pro Tip: Remote Inference for the Open-Source Profile**
If your local machine lacks the GPU power to run the `oss_high` embedding model locally (e.g., via vLLM or Ollama), you can run inference on a remote machine and point the MCP server to it:
- **Tailscale/VPN:** Set `SEMANTIC_EMBEDDING_BASE_URL=http://<tailnet-ip>:8001/v1`
- **SSH Tunnel:** Run `ssh -L 8001:localhost:8001 user@remote-gpu-machine` and set `SEMANTIC_EMBEDDING_BASE_URL=http://127.0.0.1:8001/v1`.

The generated index files are not meant to live in git history. The repo tracks
the code, workflow, and configuration needed to build/publish them; GitHub
artifacts distribute the actual runtime baseline that MCP restores locally.

### Local Workspace Management

```bash
# Inspect all registered repositories and their readiness
mcp-index repository list -v

# Check all registered repos and their local artifact/runtime readiness
mcp-index artifact workspace-status

# Refresh readiness after restoring or rebuilding local indexes
mcp-index artifact reconcile-workspace

# Prepare one repository's artifact locally, without publishing it
mcp-index artifact push --repository <name> --prepare-only
```

MRREADY freezes the rollout-facing interpretation of those commands:

- `mcp-index repository list -v`, `mcp-index repository status`, and
  `mcp-index artifact workspace-status` now surface one rollout status per
  repository: `ready`, `local_only`, `publish_failed`, `wrong_branch`,
  `stale_commit`, `missing_index`, or `partial_index_failure`.
- Query tools remain a separate fail-closed surface. If readiness is not
  `ready`, MCP search returns `index_unavailable` with
  `safe_fallback: "native_search"` instead of treating a status row as a query
  success.
- While a staged rebuild runs and its owner process is alive, queries keep
  serving the published generation: readiness stays `ready` for a same-commit
  rebuild, or reports `stale_commit` with an additive `rebuild` object while a
  newer commit is indexed, and those responses carry that readiness. A crashed
  build without semantic work stays `missing_provenance` and fail-closed. After a
  crashed build with semantic work, the previous index serves again if its commit
  is still current, and otherwise reads as `stale_commit` (see
  [`docs/SUPPORT_MATRIX.md`](docs/SUPPORT_MATRIX.md)).
- The current multi-repo verdict remains `controlled rollout only` while the
  multi-repo and STDIO surfaces are still beta.

### 🔐 Privacy & GitHub Artifact Sync

Text search and its index stay on your machine. These send data elsewhere:

- **Semantic search**, which is on by default, sends source code to the embedding
  and summary endpoints you configure, and each query to the embedding endpoint.
  If a summary endpoint fails, a hosted provider whose key is set can be used instead;
  `MCP_DEPLOYMENT_PROFILE=fleet_local` prevents that fallback.
  `SEMANTIC_SEARCH_ENABLED=false` turns semantic indexing off. To stop only the
  summaries, see [Switch Summaries or a Profile Off](docs/guides/semantic-onboarding.md#switch-summaries-or-a-profile-off).
- **A remote `QDRANT_URL`** stores vectors together with the source text of each
  chunk.
- **The `voyage` reranker** sends the query and the matching code to Voyage.
- **Publishing an artifact** uploads the index, which contains the text of the
  indexed files, to GitHub.

Controls for publishing:

- `mcp-index artifact push` filters the export by `.gitignore` and
  `.mcp-index-ignore`. Add your own patterns to `.mcp-index-ignore`.
- `mcp-index artifact push --prepare-only` writes the archive and its metadata
  locally so you can inspect them before
  [signing and publishing](docs/guides/artifact-persistence.md#publication-and-signing).
- `mcp-index repository register <path> --no-artifacts` leaves a repository out
  of automatic and workspace publishing. `mcp-index artifact push` still works
  for it.

If a workspace has a `.mcp-index.json` and no `.mcp-index/` folder, the FastAPI
gateway (`mcp-index serve`) tries to download a first index at startup. By default it installs
only a signed artifact without embeddings that names no other embedding model than
the configured one and has the index schema this version uses (or the one set in
`INDEX_SCHEMA_VERSION`). It never changes an existing `.mcp-index/`. `/search`
answers `503` until the repository is registered: run
`mcp-index repository register .` and `mcp-index repository sync`. To turn the download off, set
in `.mcp-index.json`:

```json
{
  "auto_download": false
}
```

## 🆕 Advanced Features

### Search Result Reranking

These rerankers are available, configured via the `RERANKER_TYPE` environment variable:

| Value | Reranker | Notes |
|---|---|---|
| `flashrank` | FlashRank | OSS, local, fast (~1–5 ms overhead); needs the `rerank` or `semantic` extra |
| `cross-encoder` | Cross-Encoder | OSS, local, highest quality; needs the `semantic` extra |
| `voyage` | Voyage Reranker | Cloud API, requires `VOYAGE_API_KEY`, `MCP_DEPLOYMENT_PROFILE=commercial` and `MCP_ALLOW_COMMERCIAL_EGRESS=1` |
| `none` | Disabled | Default |

```bash
export RERANKER_TYPE=flashrank   # or cross-encoder, voyage, none
```

`flashrank` and `cross-encoder` rerank keyword (BM25) results and are skipped for semantic results.
Implementation: `mcp_server/indexer/reranker.py`.

### LLM Chunk Summarization

Semantic chunks can be augmented with LLM-generated summaries before embedding, improving
retrieval of intent-based queries. Configured per-profile in `code-index-mcp.profiles.yaml`:

```yaml
summarization:
  enabled: true
  provider: openai_compatible
  model_name: gpt-5.4-nano
  base_url: "https://api.openai.com/v1"
  api_key_env: OPENAI_API_KEY
  prompt_template: "Describe this code chunk's inputs, outputs, and purpose in 2 concise sentences. Do not output code."
```

The prompt sent to the model is built in. `prompt_template` is only recorded in the profile
metadata; changing it does not change the summaries.

`enabled: false` beside these settings stops the summaries, and no code goes to a summary model. Semantic search needs
a summary of every chunk, so it becomes unavailable once new or changed code is indexed. A profile
without a `summarization` section still gets summaries, from a hosted provider if its key is set. See
[Semantic Onboarding](docs/guides/semantic-onboarding.md#switch-summaries-or-a-profile-off).

> ⚠️ **Security**: Do not summarize untrusted code with cloud LLMs. Hidden instructions in
> comments can be executed by the summarizer. See the [Security](#-security-1) section.

Implementation: `mcp_server/indexing/summarization.py`

### Security-Aware Index Sharing

`mcp-index artifact push` leaves out gitignored files and the patterns in
`.mcp-index-ignore`, unless you pass `--no-secure`. The filter works on file
names; it is not a secret scanner.

### BM25 Hybrid Search

Hybrid mode is a FastAPI gateway feature (`GET /search?mode=hybrid`). It
combines BM25 and fuzzy search; its semantic branch is disabled. Weights are
gateway environment variables:

```env
HYBRID_BM25_WEIGHT=0.5
HYBRID_FUZZY_WEIGHT=0.2
```

## 🔧 Dispatcher Configuration

The default dispatcher loads language plugins on demand and supports semantic
search. Set `MCP_USE_SIMPLE_DISPATCHER=true` for a lightweight dispatcher that
only does BM25 search. It follows `MCP_ALLOWED_ROOTS` in the same way. It only reads
indexes: the `reindex` tool and `reindex` of the Python client change nothing, so update
the index with `mcp-index repository sync`. For programmatic access, use the
[Python client](#python-client-api-beta-local-api).

### Configuration Options
Configure dispatcher behavior via environment variables:

```env
# Dispatcher settings
MCP_USE_SIMPLE_DISPATCHER=false   # Use simple dispatcher

# Semantic profiles
# MCP_PROFILES_PATH=/abs/path/to/your-profiles.yaml     # Instead of the bundled profile file

# Endpoint overrides (no need to edit the profile file). Unset or empty: the address in the
# profile, which for oss_high is http://ai:8001/v1 and http://ai:8002/v1
# SEMANTIC_EMBEDDING_BASE_URL=http://localhost:8001/v1    # Embeddings
# SEMANTIC_ENRICHMENT_BASE_URL=http://localhost:8002/v1   # Chunk summaries
```

## 🗂️ Index Management

### Index Storage

Each registered repository keeps its index in `.mcp-index/` inside the
repository. Rebuilds write a new database under `.mcp-index/generations/` and
switch to it only when it is complete; the registry records which one is active.
The folder contains your source text, and its own `.gitignore` keeps it out of Git. If Git
already tracks files in it, see [Local Index Storage](docs/LOCAL_INDEX_STORAGE.md#keep-the-index-out-of-git).

### For This Repository

Build the index of this checkout like any other, or restore a shared one if an
index artifact is available:

```bash
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository register .
mcp-index artifact pull --latest --repository <name>

# After pull, reconcile only your branch/worktree drift
mcp-index artifact sync --repository <name>

# To share your index: prepare it, then sign and publish it
mcp-index artifact push --repository <name> --prepare-only

# Optional: install the git hooks from this source checkout
mcp-index repository init-hooks
```

See [Publication and Signing](docs/guides/artifact-persistence.md#publication-and-signing) for the
steps after `--prepare-only`.

See [Git hooks](docs/GIT_HOOKS_DOCUMENTATION.md) for what they do.

### For Any Other Repository

Register it and build its index locally:

```bash
cd /path/to/your-repo
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository register .
mcp-index repository sync
```

#### Configuration

##### Semantic Search Configuration

See [Enable Semantic Search](#-enable-semantic-search) for the settings of both
options. Give the MCP server the same settings you used to build the index. For
Voyage AI, in the `.mcp.json` of your project:

```json
{
  "mcpServers": {
    "code-index-mcp": {
      "command": "mcp-index",
      "args": ["stdio"],
      "env": {
        "SEMANTIC_DEFAULT_PROFILE": "commercial_high",
        "VOYAGE_API_KEY": "your-voyage-ai-api-key-here",
        "OPENAI_API_KEY": "your-openai-key"
      }
    }
  }
}
```

On a wheel install, also add `MCP_PROFILES_PATH` to `env`.

The server label `code-index-mcp` in these examples is a client-local MCP
server ID, not the Python distribution name.

##### Index Configuration

`.mcp-index.json` in your repository supports these keys:

```json
{
  "enabled": true,
  "auto_download": true,
  "github_artifacts": {
    "enabled": true
  }
}
```

`enabled` is described under [Using Against Many Repos](#using-against-many-repos).
The other two control the gateway's first-index download at startup; either one
set to `false` turns it off. `auto_download` set to `false` also stops the
`post-merge` and `post-checkout` [Git hooks](docs/GIT_HOOKS_DOCUMENTATION.md#turning-the-hooks-off).
`"auto_upload": false` stops the `pre-push` hook.

#### Index Management
```bash
# Check a registered repository's index
mcp-index repository status

# Check a legacy code_index.db and .index_metadata.json in the current folder
mcp-index index check-compatibility

# Rebuild the index locally
export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
mcp-index repository sync --force-full

# Back up a legacy code_index.db in the current folder (not .mcp-index/)
mcp-index index backup my_backup

# Restore that backup
mcp-index index restore my_backup
```

`restore` checks the backup first and keeps the current index if the backup cannot
be used. Stop any server first; an idle one is not always detected. Both commands,
and `check-compatibility`, handle only a `code_index.db` in the current folder.

### GitHub Actions Integration

Indexes are built on developer machines, not in CI. The index workflows run only
when started by hand; `index-artifact-management.yml` validates an uploaded
artifact:

```bash
gh workflow run index-artifact-management.yml -f action=validate -f artifact_name=<name>
```

### Developer Workflow

1. **Clone Repository**
   ```bash
   git clone https://github.com/<your-username>/Code-Index-MCP.git
   cd Code-Index-MCP
   ```

2. **Build the Index**
   ```bash
   export SEMANTIC_SEARCH_ENABLED=false   # optional: skip semantic work
   mcp-index repository register .
   mcp-index repository sync
   ```
    - `mcp-index artifact sync` reconciles only your local branch/worktree drift after you restore a shared index.

3. **Make Your Changes**
   - Edit code as normal and commit; the index then updates automatically
   - While tracked files have uncommitted edits, indexed search returns `index_unavailable`

4. **Share Updates**

   To publish your index, follow
   [Publication and Signing](docs/guides/artifact-persistence.md#publication-and-signing).

### Embedding Model Compatibility

The system tracks embedding model versions to ensure compatibility:
- **`commercial_high`**: `voyage-code-3` — 2048 dimensions, dot product, float32
- **`oss_high`**: `Qwen/Qwen3-Embedding-8B` — 4096 dimensions, dot product, l2-normalized
- **Auto-detection**: System checks profile compatibility before download

Multi-profile semantic config can be provided in either:
- `SEMANTIC_PROFILES_JSON` (environment variable), or
- `code-index-mcp.profiles.yaml` (repository root).

### Artifact Strategy

- GitHub artifact pulls are full snapshot downloads, not partial remote patch fetches.
- The current compressed artifact is modest enough that full downloads stay simpler
  than a remote delta protocol.
- Efficiency comes from local incremental indexing after restore:
  - pull the latest full artifact
  - compare the restored artifact commit to local `HEAD`
  - let the watcher or local incremental reindexing reconcile added, modified,
    deleted, and renamed files
- Branch-specific remote artifacts are optional. The default strategy is to use
  the latest `main` artifact as the base and reconcile branch drift locally.

### Easy Semantic Setup (Docker-First)

Run onboarding with automatic local Qdrant startup. This needs Docker, `QDRANT_API_KEY` set,
and `docker-compose.qdrant.yml` in the current folder (or its path in `QDRANT_COMPOSE_FILE`):

```bash
mcp-index setup semantic
```

Settings precedence (highest to lowest):
1. CLI flags (for one command run)
2. Environment variables / `.env`
3. `SEMANTIC_PROFILES_JSON`
4. `code-index-mcp.profiles.yaml`
5. Built-in defaults

Exceptions: when `SEMANTIC_PROFILES_JSON` is set, the YAML file is not read and
`SEMANTIC_EMBEDDING_BASE_URL` / `SEMANTIC_ENRICHMENT_BASE_URL` do not change its profiles.
`--openai-api-base` and `--qdrant-url` are fallbacks: an address in the profile and
`QDRANT_URL` win over them. For the rules of a profile of your own, see
[Write Your Own Profile](docs/guides/semantic-onboarding.md#write-your-own-profile).

Common controls:

```bash
# Preflight checks only
mcp-index setup semantic --dry-run

# Strict mode: fail command if semantic stack isn't ready
mcp-index setup semantic --strict

# Override local embedding endpoint
SEMANTIC_EMBEDDING_BASE_URL=http://127.0.0.1:8001/v1 mcp-index setup semantic
```

The FastAPI gateway (`mcp-index serve`) picks the plugins to load by detecting the repository's languages. The STDIO server does not read these settings:
- `MCP_AUTO_DETECT_LANGUAGES=true`
- `MCP_LANGUAGE_DETECT_MAX_FILES=5000`
- `MCP_LANGUAGE_DETECT_MIN_FILES=2`

For startup-sensitive environments, enable:
- `MCP_FAST_STARTUP=true` (uses lazy plugin loading and skips file watcher startup)

When `MCP_AUTO_DETECT_LANGUAGES=true`, auto-detection takes precedence over `plugins.yaml`.
Set `MCP_AUTO_DETECT_LANGUAGES=false` to force `plugins.yaml` language selection.

For a dual-profile setup (Voyage + local vLLM/Qwen), set:
- `VOYAGE_API_KEY`
- `SEMANTIC_EMBEDDING_BASE_URL` (for example `http://127.0.0.1:8000/v1`)
- `OPENAI_API_KEY` (not needed for an endpoint assumed to be your own, such as one on a private address; anywhere else a missing or placeholder key is refused)

If you change the embedding model, semantic readiness reports the stored vectors as stale or mismatched. Rebuild them with `mcp-index repository sync --force-full`.

## 💻 Development

### Creating a New Language Plugin

1. **Create plugin structure**
   ```bash
   mkdir -p mcp_server/plugins/my_language_plugin
   cd mcp_server/plugins/my_language_plugin
   touch __init__.py plugin.py
   ```

2. **Implement the plugin interface**
   ```python
   from pathlib import Path
   from typing import Iterable

   from mcp_server.plugin_base import (
       IndexShard, IPlugin, Reference, SearchOpts, SearchResult, SymbolDef
   )

   class Plugin(IPlugin):
       lang = "my_language"

       def supports(self, path: str | Path) -> bool:
           return Path(path).suffix == ".mylang"

       def indexFile(self, path: str | Path, content: str) -> IndexShard:
           ...

       def getDefinition(self, symbol: str) -> SymbolDef | None:
           ...

       def findReferences(self, symbol: str) -> Iterable[Reference]:
           ...

       def search(self, query: str, opts: SearchOpts | None = None) -> Iterable[SearchResult]:
           ...
   ```

3. **Register the plugin** in `mcp_server/plugins/plugin_factory.py`: add its class to
   `SPECIFIC_PLUGINS` and its module path to `SPECIFIC_PLUGIN_MODULES` (the sandbox
   needs it). For a new language, also add its file extensions to `LANGUAGE_CONFIGS` in
   `mcp_server/plugins/language_registry.py`.

### Running Tests

```bash
# Run the default tests (without integration and slow tests)
pytest

# Run specific test (--no-cov: the coverage limit is meant for the whole suite)
pytest tests/test_python_plugin.py --no-cov

# Measure the current local/offloaded coverage baseline
make coverage-baseline

# Generate the local/offloaded coverage report
make coverage

# Reject tracked or staged generated coverage outputs
make coverage-artifact-guard
```

The COVERAGE contract is local/offloaded first: `make coverage` emits terminal
missing-line output plus `coverage.xml`, and `make agent-full` owns routine
coverage generation. The README badge remains deferred until a trusted event
produces real uploaded evidence.

### Architecture Visualization

```bash
# View C4 architecture diagrams
docker run --rm -p 8080:8080 \
  -v "$(pwd)/architecture":/usr/local/structurizr \
  structurizr/lite

# Open http://localhost:8080 in your browser
```

## Admin REST Interface (secondary)

> The canonical surface is MCP tool calls (`search_code`, `symbol_lookup`,
> etc.) via the STDIO runner — see the "Quick Start" sections above. The
> FastAPI REST gateway documented here is a secondary admin interface for
> diagnostics, scripting, and clients that cannot speak MCP. Its endpoints
> are not the recommended path for LLM-driven workflows.

### Admin REST Endpoints

Both endpoints need an `Authorization: Bearer <token>` header. Get a token from
`POST /api/v1/auth/login` as user `admin` with the password in `DEFAULT_ADMIN_PASSWORD`.

#### `GET /symbol`
Get symbol definition (admin/debug surface — prefer the `symbol_lookup` MCP tool):
```
GET /symbol?symbol=parseFile&repository=my-repo
```
Query parameters:
- `symbol` (required): Name of the symbol to find
- `repository` (optional): Registered repository to search

#### `GET /search`
Search for code patterns (admin/debug surface — prefer the `search_code` MCP tool):
```
GET /search?q=parse&language=python&limit=20
```
Query parameters:
- `q` (required): Search query
- `mode` (optional): `auto`, `hybrid`, `bm25`, `semantic`, `fuzzy` or `classic`
- `limit` (optional): Maximum number of results (default 20)
- `language`, `file_filter` (optional): Filter by language or file path pattern
- `repository` (optional): Registered repository to search
- `source_type` (optional): `friction` or `history`
- `friction_categories` (optional): comma-separated friction categories
- `history_labels` (optional): comma-separated history issue labels
- `history_repos` (optional): comma-separated owner/repo filters for history
  issue documents
- `include_source_metadata` (optional): include `search_source_metadata.v1`
  records on matching results

### Python Client API (beta local API)

Use the Python client when you need local programmatic access from the same
machine and registered checkout. Use MCP tools when an assistant needs the
primary LLM tool surface.

```python
from mcp_server.client import open_client
from mcp_server.client_types import ClientSearchOptions

with open_client(workspace_root="/path/to/repo") as client:
    search = client.search_code(ClientSearchOptions(query="Reflection issue"))
    symbol = client.symbol_lookup("IndexItClient")
    status = client.get_status()
```

Readiness remains fail-closed. Non-ready repositories return typed
`index_unavailable` data with `safe_fallback="native_search"` instead of
dispatching against a stale index. The beta Python client intentionally has no
remote service client.

### Response Format

`GET /search` returns a JSON list of results and `GET /symbol` returns one symbol
definition or `null`. Errors use the HTTP status code and a `detail` field.

## 🚢 Deployment

### Docker

Use the published image as shown in [Docker Setup](#-docker-setup). Its default
command starts the FastAPI admin gateway; add `index-it-mcp stdio` for the MCP
server. `docker-compose.qdrant.yml` starts a local Qdrant for semantic search.

The other Compose files are not a ready-made install path: they build from
Dockerfiles in the repository root, and those now live in `docker/dockerfiles/`.

### Production Deployment

See the [Deployment Guide](docs/DEPLOYMENT-GUIDE.md).

### System Requirements

- **Minimum**: 2GB RAM, 2 CPU cores, 10GB storage
- **Recommended**: 8GB RAM, 4 CPU cores, 50GB SSD storage
- **Large codebases**: 16GB+ RAM, 8+ CPU cores, 100GB+ SSD storage

## 📦 Releases

### Downloading Release Files

From a source checkout, list and download the files attached to a GitHub release:

```bash
# List available releases
python scripts/download-release.py --list

# Download the files of the latest release
python scripts/download-release.py --latest

# Download specific version
python scripts/download-release.py --tag v1.6.0 --output ./release
```

### Creating Releases

Maintainers can publish reviewed package and image releases; index artifacts
have a separate preparation and signing workflow:

```bash
# Prepare locally and review the release PR before merging
make agent-gate

# Only after accepted review, merge identity and publication authorization
gh workflow run "Release Automation" --ref main \
  -f mode=publish -f version=v1.6.0 -f auto_merge=false \
  -f expected_commit="$ACCEPTED_MERGE_COMMIT" -f expected_tree="$ACCEPTED_MERGE_TREE"
```

Both identity variables must come from the accepted merge record, not an
unreviewed moving branch. See [release gates](docs/operations/v13-release.md).

### Automatic Index Synchronization

Optional Git hooks sync the index after a commit and try to publish it before a
push. See [Git hooks](docs/GIT_HOOKS_DOCUMENTATION.md).

## 🤝 Contributing

We welcome contributions! Please see our [Contributing Guide](CONTRIBUTING.md) for details.

### Development Process

1. **Fork the repository**
2. **Create a feature branch** (`git checkout -b feature/amazing-feature`)
3. **Make your changes**
4. **Add tests** (a full run fails below 35% total coverage)
5. **Update documentation**
6. **Submit a pull request**

### Code Style

- Follow PEP 8 for Python code
- Use type hints for all functions
- Write descriptive docstrings
- Keep functions small and focused

## 📈 Performance

### Benchmarks

| Operation | Performance Target | Current Status |
|-----------|-------------------|----------------|
| Symbol Lookup | <100ms (p95) | ✅ Achieved - All queries < 100ms |
| Code Search | <500ms (p95) | Not always: in the matrix benchmark below, symbol-shaped queries took ~1–5 ms, a multi-word BM25 query ~380–710 ms |
| File Indexing | 10K files/min | No current measurement |

### Matrix Benchmark (2026-04-01)

| Metric | BM25-only | voyage-code-3 | Qwen3-Embedding-8B |
|---|:---:|:---:|:---:|
| Top-1 (no reranker) | 12/17 (70.6%) | **17/17 (100%)** | **17/17 (100%)** |
| Top-1 (flashrank)   | 13/17 (76.5%) | **17/17 (100%)** | **17/17 (100%)** |
| Top-1 (cross-encoder) | — | **17/17 (100%)** | **17/17 (100%)** |
| Top-1 (voyage-reranker) | — | 15/17 (88.2%) | — |
| BM25 symbol query p50 | ~1–5 ms | — | — |
| BM25 multi-word query p50 | ~380–710 ms | — | — |
| Semantic query p50 | — | ~140–810 ms | ~55–225 ms |
| Hybrid query p50 | — | ~140–650 ms | ~55–70 ms |

Full results: `docs/benchmarks/matrix_benchmark.md` / `.json`

## 🏗️ Architecture Overview

The system follows C4 model architecture patterns:

- **Workspace Definition**: defined in `architecture/workspace.dsl` and validated with Structurizr CLI
- **System Context (L1)**: Claude Code integrates via MCP sub-agents against the STDIO primary surface
- **Container Level (L2)**: 10 containers including enhanced MCP server and user documentation
- **Component Level (L3)**: Plugin system, memory management, and cross-repo coordination
- **Code Level (L4)**: 43 PlantUML diagrams documenting all system components and flows

For detailed architectural documentation, see the [architecture/](architecture/) directory.

## 🗺️ Development Roadmap

See [ROADMAP.md](ROADMAP.md) for the STDIO interoperability plan and its state.

**Current Status**: 1.6.0 (`mcp` 2.x SDK, co-installs with PMCP 3.x) published; delivered acceptance partial (wheel, image, co-installs and PMCP prepare/offline passed; PMCP rehearsal/browser not run); 1.5.1 (caps `mcp<2`) still installable; 1.2.0 through 1.5.0 and the 2.x line yanked; not deployed
- ✅ **Core Indexing**: SQLite + FTS5 for fast local search
- ✅ **Multi-Language**: Specialized and registry-backed language coverage; see `docs/SUPPORT_MATRIX.md`
- ✅ **MCP Protocol**: Verified official Python SDK compatibility over STDIO; see `docs/status/MCP_COMPATIBILITY_EVALUATION.md` for named client posture
- ✅ **Performance**: Sub-100ms symbol lookup
- 🔄 **Index Sync**: Beta support through GitHub Releases
- 🔄 **Semantic Search**: Optional feature requiring Voyage AI or a local vLLM endpoint

**Recent Improvements**:
- **⚡ Dispatcher Optimization**: Timeout protection and BM25 bypass for reliability
- **🔄 Hybrid Search**: BM25 + fuzzy search in the FastAPI gateway
- **📊 Result Ranking**: Improved relevance with score normalization
- **🔧 CLI Tools**: Full-featured `mcp-index` command for index management

### Optimization Tips

1. **Limit file size**: files above `MCP_MAX_FILE_SIZE_BYTES` (default 10 MiB) are not indexed
2. **Exclude generated files**: add patterns to `.mcp-index-ignore`
3. **Use SSD storage**: improves indexing speed
4. **Cache gateway queries in Redis**: set `CACHE_BACKEND=redis` and `REDIS_URL` for `mcp-index serve` (needs the `semantic` extra)

## 🔒 Security

- **Local-first**: Text indexing and search run locally. Semantic search sends source code to the providers you configure; see [Privacy](#-privacy--github-artifact-sync)
- **Path validation**: Prevents directory traversal attacks
- **Input validation**: MCP tool arguments are checked against each tool's JSON Schema; the gateway rejects oversized requests and suspicious URLs
- **Sensitive-file exclusions**: Indexing honors ignore policies; this is not a secret scanner. Review source and exports before sharing.
- **Plugin isolation**: Plugins run in separate worker processes with capability checks, not in an OS sandbox
- **⚠️ Semantic Summary Risks**: If you enable LLM-generated semantic summaries (lazy or comprehensive), be aware of **prompt injection vulnerabilities**. Malicious actors could place hidden instructions in code comments (e.g., in an open-source dependency) that the summarizer LLM might execute. Always review generated index metadata if summarizing untrusted code.

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 🙏 Acknowledgments

- [Tree-sitter](https://tree-sitter.github.io/) for language parsing
- [Jedi](https://jedi.readthedocs.io/) for Python analysis
- [FastAPI](https://fastapi.tiangolo.com/) for the API framework
- [Voyage AI](https://www.voyageai.com/) for embeddings
- [Anthropic](https://www.anthropic.com/) for the MCP protocol

## 📬 Contact

- **Issues**: [GitHub Issues](https://github.com/Consiliency/Code-Index-MCP/issues)

---

<p align="center">Built with ❤️ for the developer community</p>
