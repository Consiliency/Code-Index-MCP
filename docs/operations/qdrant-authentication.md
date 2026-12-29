# Qdrant authentication: migration and rollback

Tracking: Consiliency/Code-Index-MCP#106.

Server-mode Qdrant must run with an API key, and every Code-Index-MCP client must
send it. A private network or loopback binding does not replace authentication;
on a shared host, every local user can reach loopback.

## Behavior

| Surface | Before | After |
|---|---|---|
| `docker-compose.qdrant.yml`, `docker-compose.yml`, `docker/compose/development/docker-compose.development.yml` | API key commented out; Qdrant accepted anonymous calls; `qdrant/qdrant:latest`; some ports on all interfaces | `QDRANT__SERVICE__API_KEY=${QDRANT_API_KEY:?...}`: Compose refuses to render without a key; an entrypoint guard exits 64 if the key reaches the container empty; image pinned to `v1.17.0@sha256:f1c7272c...`; Qdrant ports bound to `127.0.0.1`; telemetry off |
| `docker-compose.mcp.yml` (optional `with-vectors` profile) | No key | The key is not forced at render time, so users without vectors are unaffected. The same entrypoint guard refuses to start Qdrant without a key |
| Server-mode clients (`http://` or `https://`) | Sent `QDRANT_API_KEY` if set, otherwise connected anonymously | Refuse to connect without `QDRANT_API_KEY` (`QdrantAuthConfigError`, preflight `failure_class: qdrant_api_key_missing`). No request is sent |
| File-mode (`path=`) and `:memory:` clients | No key | Unchanged. These are embedded and have no network listener |
| Health probes `/readyz`, `/healthz`, `/livez`, `/` | Open | Still open (Qdrant exempts them). All other endpoints return 401 without a valid key |

### Client inventory

These are all Qdrant client constructions in supported code. Each one now uses
`mcp_server.config.env_vars.resolve_qdrant_server_api_key()`:

- `mcp_server/utils/semantic_indexer.py` `SemanticIndexer._init_qdrant_client`. This covers
  every `SemanticIndexer` user: `semantic_indexer_registry.py`, which the gateway and the
  STDIO server use, and the plugin semantic path (`plugin_base_enhanced.py`, which logs a
  warning and disables semantic search on `QdrantAuthConfigError`).
- `mcp_server/setup/semantic_preflight.py`: the `check_qdrant` and `check_qdrant_collection`
  HTTP probes, and `bootstrap_active_profile_collection`.
- `mcp_server/cli/index_management.py` `_get_vector_backend_status`. The key is resolved
  before the broad `except`, so a missing key is reported instead of hidden.
- `mcp_server/cli/collection_commands.py` `_connect`, for `mcp-index repository collections`.
- `mcp_server/artifacts/secure_export.py` export from a server backend.
- `mcp_server/setup/qdrant_autostart.py`, through `check_qdrant`. Autostart runs
  `docker-compose.qdrant.yml`, which now needs `QDRANT_API_KEY` in the environment.
- Scripts: `scripts/utilities/debug_semantic_search.py` uses the resolver.
  `scripts/v13_qdrant_smoke.py` and `scripts/v13_pmcp_pilot.py` start their disposable
  servers with a random key for each run. Docker receives the key by name only, so it
  never appears in argv. The pilot writes the key into its private fixture `.mcp.json`
  next to its existing per-run guard token.
  `scripts/semantic_canary.py` (#113) reads `QDRANT_API_KEY` from its environment, sends it
  in in-process headers and passes it to its stdio server child by environment only; see
  `docs/operations/semantic-canary.md`.

Not migrated:

- `mcp_server/utils/semantic_discovery.py` and the `scripts/*` maintenance utilities
  that open file-mode (`path=`) stores. There is no network listener.
- The frozen benchmark record `benchmarks/retrieval_eval/runs/inferbound-v10/run_inference_gate.py`,
  the legacy `tests/root_tests/` files (excluded by
  `norecursedirs` in `pytest.ini`) and `archive/`. Run against an
  authenticated server, these fail with HTTP 401. They do not bypass authentication.
- GitHub workflows. Only the `semantic-canary-tier-a` job in `ci-cd-pipeline.yml` talks to
  a Qdrant server: a disposable one with a random key for each test.
  `index-artifact-management.yml` only packages the file-mode `vector_index.qdrant` directory.
- `k8s/deployment.yaml` already maps `QDRANT_API_KEY` from the key `qdrant-api-key` of the
  Secret `code-index-mcp-secrets`.
  It stays `optional: true` because Kubernetes semantic search is optional. The client
  now fails closed when a server URL is used without the key. The repository ships no
  Qdrant server manifest for Kubernetes.

### Deployment consumer inventory

The list above covers clients in this repository. Each deployment also needs its own
inventory. Record every client that can reach the deployment, whether it is running,
scheduled, dormant or unreachable to the operator. For each client, record: owner, state
(active/inactive/unknown), the client artifact and interpreter, mode (server, file or
memory), the credential **source name** (never the value), the transport, whether it
needs read or write access, its test receipt and the remaining action. A client you
cannot inspect, such as another user's configuration or a remote host behind a tunnel,
stays `unknown` with a named owner. Finding no running client does not show that none
exists.

## Configuration

- `QDRANT_API_KEY`: the key. Use at least 32 random bytes, for example
  `python -c "import secrets; print(secrets.token_urlsafe(32))"`, stored in a secret
  manager and injected with `op run` or a mode-600 env file. Never commit it or pass it
  in a command line.
- `QDRANT_REQUIRE_API_KEY` defaults to `true`. `false` is only for a disposable,
  unauthenticated test server. It is not a rollback mechanism.

Qdrant also supports `QDRANT__SERVICE__READ_ONLY_API_KEY` and JWT RBAC. Code-Index-MCP
writes vectors, so it needs the full key. A read-only key can be added for read-only
consumers later. This change does not configure one.

Transport: the shipped Compose files use plain HTTP on loopback or on a private Compose
network. If a client reaches Qdrant across hosts, enable Qdrant TLS
(`QDRANT__SERVICE__ENABLE_TLS` with certificates) or tunnel it. qdrant-client warns when
it sends a key over plain HTTP.

## Migration (owner-approved maintenance window)

Qdrant has no hot reload of the API key and no dual-key overlap. Enabling the key
needs a container restart, and clients without the key fail until they are updated.
Plan for downtime.

1. Inventory the deployment. Record the container identity (`docker inspect` image,
   image ID, mounts and compose files) and confirm that its environment contains
   `QDRANT__SERVICE__API_KEY`. Print only the variable names, never the values.
2. Back up the storage. Take a Qdrant snapshot of each collection with the current
   credentials, or stop the container and copy the storage directory. Verify the
   backup's size and file count, and record a SHA-256 manifest of its files, before you
   continue.
3. Provision the key in the secret manager. Do not create or rotate it without
   owner approval.
4. Update every client environment that sets `QDRANT_URL` with the same
   `QDRANT_API_KEY`: MCP server `.mcp.env` and `.mcp.json` entries, CI or scheduled
   jobs if any, and operator shells. Source and editable checkouts also load
   `.env.local`, `.env` and `.env.native` from the checkout root
   (`mcp_server/config/environment.py` `load_local_env_files`) unless
   `PYTHON_DOTENV_DISABLED=1` is set. The STDIO server uses the same loader. Older releases
   also read the first `.env` in or above the folder the package is installed in.
   Values already in the process environment win.
   Treat a `QDRANT_API_KEY` or `QDRANT_URL` in those files as a client credential source.
5. Restart Qdrant through the repository Compose file with the key in the environment:
   `op run --env-file=<env> -- docker compose -f docker-compose.qdrant.yml [-f <host override>] up -d qdrant`.
   In the merged model, `environment` takes precedence over `env_file`, so a host
   override that supplies the key through `env_file` must provide the same value as
   `QDRANT_API_KEY`. Otherwise drop the `env_file` from the override.
6. Read back the result:
   - `GET /readyz` returns 200.
   - Anonymous `GET /collections` returns 401.
   - `GET /collections` with the key returns 200, and the expected collections and point
     counts are present.
   - `mcp-index setup semantic --dry-run` reports `Qdrant check: ready`. It needs
     `SEMANTIC_SEARCH_ENABLED=true`. Without `--dry-run` it can start a container and
     create a collection.
   - If semantic search is enabled for this deployment, run a semantic search as a
     separate check (see below). It is not part of the authentication readback.
   - The running container matches the reviewed Compose inputs: its
     `com.docker.compose.config-hash` label equals the hash from step 5's exact command
     with `config --hash qdrant` in place of `up -d qdrant`, including the same `op run`
     wrapper, `--env-file` and `-f` files. It prints `qdrant <hash>`; compare the hash
     field. Without the wrapper the command fails, and with a different key value it
     reports a different hash, so only a mismatch from the same invocation is drift.
     Do not run `docker compose config` without `--hash`, because it renders the key.
7. Restart the MCP clients and confirm that readiness is `ready`.

## Rollback

Never roll back by removing the API key, by setting `QDRANT_REQUIRE_API_KEY=false` on a
production client, or by restoring the previous anonymous configuration. Those restore
the unsafe state that #106 removes.

- **Client cannot authenticate (401 or `qdrant_api_key_missing`):** stop here and keep
  failing closed. Fix the client's `QDRANT_API_KEY` from the secret manager. Until then a
  `search_code` query with `semantic: true` fails with `semantic_search_failed` and does
  not fall back to lexical search. Lexical (SQLite) search keeps working.
- **Qdrant does not start (guard exit 64, or a Compose render error):** the key did not
  reach the container. Fix the injection and run the restart again. The data on disk
  has not changed.
- **Data problem after the restart:** stop the container, move the failed storage
  aside (keep it), check the backup against its SHA-256 manifest, restore the backup from
  step 2 into the storage path, and start it again with the API key still required.
- **Code regression:** revert this change's commits. The authenticated server
  configuration can stay in place, because the previous client code sends
  `QDRANT_API_KEY` whenever it is set.

## Verification in this repository

- `tests/test_qdrant_api_key.py` covers unit-level fail-closed behavior and key
  propagation for `SemanticIndexer`, the preflight, `index_management.py` and
  `secure_export.py`. `tests/test_collection_commands.py` covers the missing key for
  `mcp-index repository collections`.
- `tests/integration/test_qdrant_auth_container.py` (marker `integration`) starts the
  repository `docker-compose.qdrant.yml` in a disposable Compose project. It checks:
  - rendering is refused without a key;
  - the container refuses to start with an empty key;
  - anonymous reads, writes, `/telemetry` and `/metrics`, and reads with a wrong key, get 401;
  - default clients fail closed before connecting;
  - an authorized client creates, writes, queries and deletes a synthetic collection.

  It skips when Docker or the pinned image is unavailable:
  `uv run --extra dev pytest tests/integration/test_qdrant_auth_container.py -m integration --no-cov`.

Synthetic create, write, query and delete checks prove authentication only. They do not
show that embedding-backed MCP semantic search works. Track that check separately.

A source change does not prove that a running deployment is repaired. Only the
readback in step 6 against the live service shows that.
