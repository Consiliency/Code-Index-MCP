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
- **Description**: Repository that the STDIO tools use when a call names none, and the only root for path arguments when `MCP_ALLOWED_ROOTS` is unset
- **Type**: Path
- **Default**: Current working directory
- **Example**: 
  ```bash
  export MCP_WORKSPACE_ROOT="/home/user/projects/my-repo"
  ```

### `MCP_ALLOWED_ROOTS`
- **Description**: OS-path-separator-separated list of allowed roots. Path arguments outside them are refused, and search, symbol and graph answers leave out files outside them. See `docs/security/path-guard.md` for what is not limited
- **Type**: String (`:` on Unix, `;` on Windows; comma accepted only as a legacy fallback)
- **Default**: Unset. Answers are then not limited, the HTTP gateway checks no roots, and the STDIO tools accept only paths inside `MCP_WORKSPACE_ROOT`, or else the current working directory
- **Example**: 
  ```bash
  export MCP_ALLOWED_ROOTS="/home/user/projects:/workspace"
  ```

## Indexing Configuration

### `SEMANTIC_SUMMARY_PASS_BUDGET`
- **Description**: Maximum number of summary passes in one repository-wide semantic rebuild, applied only when the rebuild covers more than one file. Each pass covers one file, or one chunk of a Markdown or text file, and vectors are written only after every chunk in scope has an authoritative summary. When the budget runs out first, the rebuild stops its semantic work with `semantic_stage: blocked_missing_summaries` and publishes the text together with the summaries written so far. Semantic search stays unavailable until the rest is done: each new commit or `mcp-index repository sync` for that repository continues with the missing summaries, up to this budget again. To finish a large first build in one go, use `0` (unbounded) or a summary prefill with `mcp-index repository summarize` (see "Large First Semantic Build" in `docs/guides/semantic-onboarding.md`). Unset, blank, non-integer and negative values use the default (Consiliency/Code-Index-MCP#121).
- **Type**: Integer (`0` = unbounded)
- **Default**: `8`
- **Example**:
  ```bash
  export SEMANTIC_SUMMARY_PASS_BUDGET=0  # Summarize the whole repository before embedding
  ```

### `SEMANTIC_STAGE_TIMEOUT_SECONDS`
- **Description**: Time limit for semantic work: summaries, embedding and vector writes together. A full build has one limit for the whole repository. An incremental update has one for each changed file. When the limit runs out, semantic work stops and the build names this setting. A staged build, such as `mcp-index repository sync`, still publishes its text and reports semantic search as not ready. An update written directly to the current index has already stored that file's text. If vector writes are still running 5 seconds later, the process exits with code 1. Changing it does not affect `SEMANTIC_PREFLIGHT_TIMEOUT_SECONDS`, which also limits each check of the semantic preflight. Unset and blank values use the default. Zero, negative and non-numeric values also use it and log a warning; there is no unlimited value.
- **Type**: Number (seconds)
- **Default**: 12 times `SEMANTIC_PREFLIGHT_TIMEOUT_SECONDS`, at least `60` (`120` with default settings)
- **Example**:
  ```bash
  export SEMANTIC_STAGE_TIMEOUT_SECONDS=14400  # Allow four hours for a large first build
  ```

### `SEMANTIC_SEARCH_ENABLED`
- **Description**: Build and search semantic vectors. A build sends source text to the summary and embedding endpoints of the active profile
- **Type**: `true` or `false`
- **Default**: `true`, or `false` with `MCP_DEPLOYMENT_PROFILE=lexical_only`

### `SEMANTIC_DEFAULT_PROFILE`
- **Description**: Semantic profile to use, by its ID in `SEMANTIC_PROFILES_JSON` or `code-index-mcp.profiles.yaml`. `legacy-default` selects the first one
- **Type**: String
- **Default**: Unset or empty: `oss_high`, or a built-in Voyage profile if there is no profile file

### `SEMANTIC_EMBEDDING_BASE_URL`
- **Description**: Address of the OpenAI-compatible embedding endpoint. Replaces the one of every profile in the profile file; Voyage profiles use none. It does not change profiles in `SEMANTIC_PROFILES_JSON`
- **Type**: URL
- **Default**: Unset or empty: the address in the profile, `http://ai:8001/v1` for `oss_high`

### `SEMANTIC_ENRICHMENT_BASE_URL`
- **Description**: Address of the OpenAI-compatible endpoint for chunk summaries. Replaces the one of every profile in the profile file that has settings under `summarization`; the profile keeps its key. It does not change profiles in `SEMANTIC_PROFILES_JSON`
- **Type**: URL
- **Default**: Unset or empty: the address in the profile, `http://ai:8002/v1` for `oss_high`

## Qdrant Configuration

### `QDRANT_URL`
- **Description**: URL of the Qdrant server that stores the vectors for semantic search
- **Type**: URL
- **Default**: None. Without it, or with `QDRANT_USE_SERVER=false`, a staged build such as `mcp-index repository sync` stores the vectors in a local folder. `setup semantic` and updates written directly to the current index still need a server, by default at `http://localhost:6333`

### `QDRANT_API_KEY`
- **Description**: Key for server-mode Qdrant; must match the server's `QDRANT__SERVICE__API_KEY`. See `docs/operations/qdrant-authentication.md`.
- **Type**: String
- **Default**: None (required in server mode)

## API Keys and External Services

### `VOYAGE_API_KEY`
- **Description**: API key for Voyage AI code embeddings service
- **Type**: String
- **Default**: None. Required only for a semantic profile that uses Voyage, such as `commercial_high`, or if there is no profile file. The bundled default profile, `oss_high`, does not use it
- **Example**: 
  ```bash
  export VOYAGE_API_KEY="pa-xxxxxxxxxxxxx"
  ```
- **Security**: Store in secure keyring or secrets manager

### `OPENAI_API_KEY`
- **Description**: Key for the OpenAI-compatible endpoints that write chunk summaries and, in the `oss_high` profile, embeddings. Not sent to an endpoint whose profile names another key variable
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
- **Description**: Time-to-live in seconds for cache entries stored without their own. Cached symbol and search results use `QUERY_CACHE_SYMBOL_TTL`, `QUERY_CACHE_SEARCH_TTL` and `QUERY_CACHE_SEMANTIC_TTL` instead
- **Type**: Integer
- **Default**: `3600`

## Development and Debug

### `MCP_DEBUG`
- **Description**: Log the first 200 characters of each STDIO tool response, which can include source code, to stderr
- **Type**: `0` or `1`
- **Default**: `0`
- **Example**: 
  ```bash
  export MCP_DEBUG=1
  ```

## Watcher and Index Build Configuration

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
- **Description**: How long a staged rebuild's SQLite snapshot (the copy of the active index into a new generation, also used by artifact export and to restore an artifact with an older schema) may go without copying any new pages before it fails with `SnapshotStalledError` ("SQLite generation snapshot made no progress for N s at X/Y pages"). There is no total time limit: a large index on a busy volume takes as long as it needs while pages keep advancing. A service shutdown still aborts the copy within one backup step (about 1 MB). While a force-full rebuild snapshots, `repository status` reports a running trace as stale only after this window (Consiliency/Code-Index-MCP#112).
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

The test, benchmark and bulk indexing scripts in `scripts/` still load a `.env` in their own
way.

`MCP_REPO_REGISTRY` in one of these files moves the registry (default
`~/.mcp/repository_registry.json`) for every repository you manage from that checkout. A relative path starts at the checkout root. Each process that takes the
registry from a file names both on stderr.

## File Size Limit

### `MCP_MAX_FILE_SIZE_BYTES`
- **Description**: Maximum size (in bytes) of a single file for indexing operations
- **Type**: Integer
- **Default**: `10485760` (10 MiB)
- **Getter**: `mcp_server.config.env_vars.get_max_file_size_bytes()`
- **Enforced**: The indexer leaves out larger files, except JSON and JSONL files that have a
  bounded index path. A staged rebuild, such as `mcp-index repository sync --force-full`,
  leaves them out without a log message.

## Plugin Sandbox, Retention and Logging

### `MCP_PLUGIN_SANDBOX_DISABLE`
- **Description**: Opt out of plugin sandboxing (disabled=1 means run unsandboxed). Plain text and the languages that the support matrix calls disabled by default are then indexed too. Other files are stored as with the sandbox, unless a variable that changes a plugin is set, such as `MARKDOWN_MAX_CHUNK_TOKENS`: sandbox workers do not see it. After a change of the setting, the sync after the next commit, or `mcp-index repository sync --force-full`, adds or removes those files
- **Type**: Boolean (`0`/`1`)
- **Default**: `0` (sandbox ON)
- **Example**:
  ```bash
  export MCP_PLUGIN_SANDBOX_DISABLE=1  # Disable sandbox (not recommended)
  ```
- **Security**: The sandbox runs each plugin in a separate process, without your environment variables, and guards Python's file, network and SQLite calls. It does not block child processes or native code, so it does not contain a hostile plugin. Without it there is also no time limit for a file. Only disable it if you fully trust all loaded plugins.

### `MCP_ARTIFACT_RETENTION_COUNT`
- **Description**: Number of newest releases that `python -m mcp_server.cli retention prune` keeps, whatever their age. Same as `--keep-latest-n`
- **Type**: Integer
- **Default**: None. The command stops if neither this, `MCP_ARTIFACT_RETENTION_DAYS` nor their options are set
- **Example**:
  ```bash
  export MCP_ARTIFACT_RETENTION_COUNT=5  # Keep the 5 newest releases
  ```

### `MCP_ARTIFACT_RETENTION_DAYS`
- **Description**: `python -m mcp_server.cli retention prune` deletes only releases older than this many days. Same as `--older-than-days`
- **Type**: Integer
- **Default**: None (no age limit)
- **Example**:
  ```bash
  export MCP_ARTIFACT_RETENTION_DAYS=14  # Delete releases older than 14 days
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

## Deployment and Security

### `MCP_ENVIRONMENT`
- **Description**: Deployment environment (gates validation fatals and JSON log default)
- **Type**: String
- **Default**: `NODE_ENV`, `ENVIRONMENT` or `ENV` if set, otherwise `development`
- **Valid Values**: `production`, `staging`, `development`, `testing`
- **Example**:
  ```bash
  export MCP_ENVIRONMENT=production
  ```
- **Security**: With exactly `MCP_ENVIRONMENT=production`, the gateway does not start if `JWT_SECRET_KEY` begins with a well-known weak word or `RATE_LIMIT_REQUESTS` is above 1000. Otherwise, such a key only causes a warning. In every environment, `mcp-index serve` needs a `JWT_SECRET_KEY` of at least 32 characters and a strong `DEFAULT_ADMIN_PASSWORD`, and ignores `*` in `CORS_ORIGINS`.

### `JWT_SECRET_KEY`
- **Description**: Secret key for JWT token signing
- **Type**: String
- **Default**: None (required by `mcp-index serve`)
- **Example**:
  ```bash
  export JWT_SECRET_KEY=$(openssl rand -hex 32)
  ```
- **Security**: Generate with `openssl rand -hex 32`. `mcp-index serve` does not start with fewer than 32 characters. In production it also refuses a key that begins with a well-known weak word, such as `secret` or `changeme`.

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

## Variables Without Effect

Setting these variables has no effect at present:

- `MCP_ARTIFACT_FULL_SIZE_LIMIT`: artifacts are always published as full snapshots
- `MCP_AUTO_INDEX` and `MCP_AUTO_INDEX_MAX_FILES`: to stop automatic indexing of a
  repository, register it with `mcp-index repository register <path> --no-auto-sync`
- `MCP_DISK_READONLY_THRESHOLD_MB`
- `MCP_LOG_LEVEL`, which the `.mcp.json` templates set
- `MCP_PLUGIN_TIMEOUT`
- `MCP_PUBLISH_ROLLBACK_ENABLED`
