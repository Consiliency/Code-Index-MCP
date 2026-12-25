# Environment Variables Reference

This document lists the main environment variables Code-Index-MCP reads, with their purposes, default values and usage examples.

## Core Server Configuration

### `MCP_SERVER_HOST`
- **Description**: The host address for the MCP FastAPI server
- **Type**: String
- **Default**: `"127.0.0.1"`
- **Example**: 
  ```bash
  export MCP_SERVER_HOST="0.0.0.0"  # Listen on all interfaces
  ```

### `MCP_SERVER_PORT`
- **Description**: The port number for the MCP FastAPI server
- **Type**: Integer
- **Default**: `8765`
- **Example**: 
  ```bash
  export MCP_SERVER_PORT=8080
  ```

## File System Configuration

### `MCP_WORKSPACE_ROOT`
- **Description**: Root directory for code indexing operations
- **Type**: Path
- **Default**: Current working directory
- **Example**: 
  ```bash
  export MCP_WORKSPACE_ROOT="/home/user/projects"
  ```

### `MCP_ALLOWED_ROOTS`
- **Description**: OS-path-separator-separated list of allowed roots for indexing and read tools (security feature)
- **Type**: String (`:` on Unix, `;` on Windows; comma accepted only as a legacy fallback)
- **Default**: Current workspace only
- **Example**: 
  ```bash
  export MCP_ALLOWED_ROOTS="/home/user/projects:/workspace"
  ```

## Indexing Configuration

### `SEMANTIC_SUMMARY_PASS_BUDGET`
- **Description**: Maximum number of summary passes in one repository-wide semantic rebuild, applied only when the rebuild covers more than one file. Each pass summarizes the chunks of one file, and vectors are written only after every chunk in scope has an authoritative summary. When the budget runs out first, the rebuild stops its semantic work with `semantic_stage: blocked_missing_summaries` and publishes the text together with the summaries written so far. Semantic search stays unavailable until the rest is done: each new commit or `mcp-index repository sync` for that repository continues with the missing summaries, up to this budget again. To finish a large first build in one go, use `0` (unbounded) or a summary prefill with `mcp-index repository summarize` (see "Large First Semantic Build" in `docs/guides/semantic-onboarding.md`). Unset, blank, non-integer and negative values use the default (Consiliency/Code-Index-MCP#121).
- **Type**: Integer (`0` = unbounded)
- **Default**: `8`
- **Example**:
  ```bash
  export SEMANTIC_SUMMARY_PASS_BUDGET=0  # Summarize the whole repository before embedding
  ```

### `SEMANTIC_STAGE_TIMEOUT_SECONDS`
- **Description**: Time limit for semantic work: summaries, embedding and vector writes together. A full build has one limit for the whole repository. An incremental update has one for each changed file. When the limit runs out, semantic work stops and the build names this setting. A staged build, such as `mcp-index repository sync`, still publishes its text and reports semantic search as not ready. An update written directly to the current index has already stored that file's text. If vector writes are still running 5 seconds later, the process exits with code 1. Changing it does not affect `SEMANTIC_PREFLIGHT_TIMEOUT_SECONDS`, which also controls health checks. Unset and blank values use the default. Zero, negative and non-numeric values also use it and log a warning; there is no unlimited value.
- **Type**: Number (seconds)
- **Default**: 12 times `SEMANTIC_PREFLIGHT_TIMEOUT_SECONDS`, at least `60` (`120` with default settings)
- **Example**:
  ```bash
  export SEMANTIC_STAGE_TIMEOUT_SECONDS=14400  # Allow four hours for a large first build
  ```

## Qdrant Configuration

### `QDRANT_URL`
- **Description**: URL of the Qdrant server used for semantic search
- **Type**: URL
- **Default**: `http://localhost:6333`

### `QDRANT_API_KEY`
- **Description**: Key for server-mode Qdrant; must match the server's `QDRANT__SERVICE__API_KEY`. See `docs/operations/qdrant-authentication.md`.
- **Type**: String
- **Default**: None (required in server mode)

## API Keys and External Services

### `VOYAGE_API_KEY`
- **Description**: API key for Voyage AI code embeddings service
- **Type**: String
- **Default**: None (required for semantic search)
- **Example**: 
  ```bash
  export VOYAGE_API_KEY="pa-xxxxxxxxxxxxx"
  ```
- **Security**: Store in secure keyring or secrets manager

### `OPENAI_API_KEY`
- **Description**: Key for the OpenAI-compatible endpoints that write chunk summaries and, in the `oss_high` profile, embeddings
- **Type**: String
- **Default**: None. Indexing needs no key for an endpoint assumed to be your own, such as one on a private address. For any other endpoint, a missing, blank or placeholder key is refused, and nothing is sent to that endpoint. See `docs/guides/semantic-onboarding.md` for the rule
- **Example**: 
  ```bash
  export OPENAI_API_KEY="sk-xxxxxxxxxxxxx"
  ```
- **Security**: Never commit to version control

## Gateway Cache Configuration

### `CACHE_MAX_ENTRIES`
- **Description**: Maximum number of entries in the gateway's memory cache
- **Type**: Integer
- **Default**: `1000`

### `CACHE_DEFAULT_TTL`
- **Description**: Cache time-to-live in seconds
- **Type**: Integer
- **Default**: `3600`

## Plugin Configuration

### `MCP_PLUGIN_TIMEOUT`
- **Description**: Maximum time to load a plugin (seconds)
- **Type**: Integer
- **Default**: `5`
- **Example**: 
  ```bash
  export MCP_PLUGIN_TIMEOUT=10
  ```

## Development and Debug

### `MCP_DEBUG`
- **Description**: Log each MCP tool response, including the source code in it, to stderr
- **Type**: `0` or `1`
- **Default**: `0`
- **Example**: 
  ```bash
  export MCP_DEBUG=1
  ```

## Artifact & Watcher Configuration

### `MCP_ARTIFACT_FULL_SIZE_LIMIT`
- **Description**: Byte threshold above which the artifact publisher switches to delta mode (requires a previously recorded artifact ID). Introduced in P14 SL-4 (`mcp_server/artifacts/delta_policy.py`).
- **Type**: Integer (bytes)
- **Default**: `524288000` (500 MB)
- **Example**:
  ```bash
  export MCP_ARTIFACT_FULL_SIZE_LIMIT=104857600  # Force delta above 100 MB
  ```

### `MCP_WATCHER_SWEEP_MINUTES`
- **Description**: Interval in minutes between full-tree periodic sweeps performed by `WatcherSweeper` to recover events dropped by inotify/FSEvents. Introduced in P14 SL-5 (`mcp_server/watcher/sweeper.py`). The sweep compares the index with exactly the files the indexer stores (the shared admission predicate), and does not reconcile identical drift again until the tracked tree changes. Drift is only treated as handled after a reconciling rebuild actually published; a failed or refused rebuild is retried on the next sweep, then with backoff (skipping 1, 3, 7 and at most 15 sweeps) until one succeeds or the tree changes (Consiliency/Code-Index-MCP#114).
- **Type**: Integer (minutes)
- **Default**: `60`
- **Example**:
  ```bash
  export MCP_WATCHER_SWEEP_MINUTES=30  # Sweep every 30 minutes
  ```

### `MCP_INDEX_GENERATION_RETENTION`
- **Description**: Number of previous index generations kept for rollback, besides the live one, when a rebuild publishes a new generation. Only generations recorded in `generations/generation-history.json` (published or failed by this version) are ever pruned, together with their SQLite sidecars and local semantic directory; the newest failed generation is kept as evidence. Never pruned: generations without a record (for example from before the upgrade), generations any registry entry references, generations pinned with an empty `generations/<id>.keep` file, and generations a reader may still hold open. Quarantine copies and Qdrant server collections are not touched (Consiliency/Code-Index-MCP#114). To delete the server collections of removed generations, see "Retire Old Qdrant Collections" in `docs/guides/semantic-onboarding.md`.
- **Type**: Integer
- **Default**: `2` (values below `1` are treated as `1`)
- **Example**:
  ```bash
  export MCP_INDEX_GENERATION_RETENTION=3  # Keep live plus three previous generations
  ```

### `MCP_INDEX_SNAPSHOT_STALL_SECONDS`
- **Description**: How long a staged rebuild's SQLite snapshot (the copy of the active index into a new generation, also used by artifact export and restore) may go without copying any new pages before it fails with `SnapshotStalledError` ("SQLite generation snapshot made no progress for N s at X/Y pages"). There is no total time limit: a large index on a busy volume takes as long as it needs while pages keep advancing. A service shutdown still aborts the copy within one backup step (about 1 MB). While a force-full rebuild snapshots, `repository status` reports a running trace as stale only after this window (Consiliency/Code-Index-MCP#112).
- **Type**: Number (seconds)
- **Default**: `120` (values below `5` are treated as `5`; invalid values use the default)
- **Example**:
  ```bash
  export MCP_INDEX_SNAPSHOT_STALL_SECONDS=300  # Tolerate five-minute I/O stalls
  ```

### `MCP_INDEX_GIT_TIMEOUT_SECONDS`
- **Description**: Time limit for each git command a staged rebuild runs: listing the committed tree, reading each committed blob, and the before-publish provenance check (`rev-parse`, `diff --quiet`). Exceeding it fails the rebuild with a described error (`Committed input snapshot exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS` or `Git source check exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS`); a timeout is never reported as "Repository changed". A service shutdown kills a running git command within about 0.25 s (Consiliency/Code-Index-MCP#112).
- **Type**: Number (seconds)
- **Default**: `300` (values below `10` are treated as `10`; invalid values use the default)
- **Example**:
  ```bash
  export MCP_INDEX_GIT_TIMEOUT_SECONDS=600
  ```

## Environment File Loading

A source checkout reads `.env.local`, `.env` and `.env.native` from the root of the
Code-Index-MCP checkout, in that order. The first value found wins, and variables
already set in the process always win, including those from a client's `env` block. The
`mcp-index` commands, the STDIO server, the gateway and the Python client all follow this
order. Nothing else is read: not a `.env` in the current folder, in the repository being
indexed, or in a folder above the installation. An installed package has no checkout, so set
real environment variables there. Set `PYTHON_DOTENV_DISABLED=1` to skip loading.

A few development helpers still load a `.env` in their own way: the test, benchmark and bulk
indexing scripts in `scripts/`, the launcher that `codex-setup.sh` writes, and images you
build from `Dockerfile.standard`.

`MCP_REPO_REGISTRY` in one of these files moves the registry for every repository you manage
from that checkout. A relative path starts at the checkout root. Each process that takes the
registry from a file names both on stderr.

## P17 enforced (wired in P17)

### `MCP_MAX_FILE_SIZE_BYTES`
- **Description**: Maximum size (in bytes) of a single file for indexing operations
- **Type**: Integer
- **Default**: `10485760` (10 MiB)
- **Getter**: `mcp_server.config.env_vars.get_max_file_size_bytes()`
- **Enforced**: The indexer skips files larger than this
  value; oversize files are logged at WARNING level and excluded from the index without
  stalling the indexer. Wired in P17 SL-2 (`mcp_server/dispatcher/dispatcher_enhanced.py`).

## P18 enforced (Enforcement + Artifact Resilience + Ops)

### `MCP_PLUGIN_SANDBOX_DISABLE`
- **Description**: Opt out of plugin sandboxing (disabled=1 means run unsandboxed)
- **Type**: Boolean (`0`/`1`)
- **Default**: `0` (sandbox ON)
- **Example**:
  ```bash
  export MCP_PLUGIN_SANDBOX_DISABLE=1  # Disable sandbox (not recommended)
  ```
- **Security**: Default-on sandbox prevents plugins from accessing the filesystem, network, and subprocess APIs outside approved capabilities. Only disable if you fully trust all loaded plugins.

### `MCP_ARTIFACT_RETENTION_COUNT`
- **Description**: Maximum number of artifact revisions to retain per artifact (used by retention janitor)
- **Type**: Integer
- **Default**: `10`
- **Getter**: `mcp_server.config.env_vars.get_artifact_retention_count()`
- **Example**:
  ```bash
  export MCP_ARTIFACT_RETENTION_COUNT=5  # Keep only the 5 most recent revisions
  ```

### `MCP_ARTIFACT_RETENTION_DAYS`
- **Description**: Maximum age (in days) for retained artifact revisions (used by retention janitor)
- **Type**: Integer
- **Default**: `30`
- **Getter**: `mcp_server.config.env_vars.get_artifact_retention_days()`
- **Example**:
  ```bash
  export MCP_ARTIFACT_RETENTION_DAYS=14  # Retain artifacts for 14 days
  ```

### `MCP_LOG_FORMAT`
- **Description**: Force JSON log formatter regardless of environment
- **Type**: String
- **Default**: Unset (format determined by `MCP_ENVIRONMENT`)
- **Valid Values**: `json`
- **Example**:
  ```bash
  export MCP_LOG_FORMAT=json  # Force JSON logs in all environments
  ```
- **Note**: When `MCP_ENVIRONMENT=production` or `MCP_LOG_FORMAT=json`, logs emit as JSON with fields: `timestamp`, `level`, `name`, `message`, and additional context fields.

### `MCP_LOG_FILE`
- **Description**: Also write server logs to this file. Set it in the process environment or in a [local env file](#environment-file-loading). The server does not start if the path cannot be written
- **Type**: Path
- **Default**: Unset (stderr only)

## P17 enforced (Durability & Multi-Instance Safety)

### `MCP_ENVIRONMENT`
- **Description**: Deployment environment (gates validation fatals and JSON log default)
- **Type**: String
- **Default**: `development`
- **Valid Values**: `production`, `staging`, `development`, `testing`
- **Example**:
  ```bash
  export MCP_ENVIRONMENT=production
  ```
- **Security**: In production, weak credentials (JWT, password, CORS wildcard, permissive rate-limit) are fatal and cause startup failure. In other environments these checks only log warnings, but `mcp-index serve` always needs `JWT_SECRET_KEY` and a strong `DEFAULT_ADMIN_PASSWORD`.

### `JWT_SECRET_KEY`
- **Description**: Secret key for JWT token signing
- **Type**: String
- **Default**: None (required by `mcp-index serve`, and in production)
- **Example**:
  ```bash
  export JWT_SECRET_KEY=$(openssl rand -hex 32)
  ```
- **Security**: Generate with `openssl rand -hex 32`. Weak values (length < 32 hex chars / 16 bytes) are fatal in production, warn in dev.

### `DEFAULT_ADMIN_PASSWORD`
- **Description**: Default admin account password
- **Type**: String
- **Default**: None (required by `mcp-index serve`)
- **Security**: Needs at least 8 characters (`PASSWORD_MIN_LENGTH`), with three of upper case, lower case, digit and symbol. `mcp-index serve` does not start with a weaker password.

### `MCP_ATTESTATION_MODE`
- **Description**: Artifact attestation enforcement level
- **Type**: String
- **Default**: `enforce`
- **Valid Values**: `enforce`, `warn`, `skip`; `warn` and `skip` accept unverified artifacts
- **Example**:
  ```bash
  export MCP_ATTESTATION_MODE=warn  # Log warnings instead of failing
  ```

## Reserved (not yet enforced)

`MCP_DISK_READONLY_THRESHOLD_MB` and `MCP_PUBLISH_ROLLBACK_ENABLED` have getters in
`mcp_server.config.env_vars`, but nothing uses their values yet.
