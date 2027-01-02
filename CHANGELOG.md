# Changelog

All notable changes to Code-Index-MCP will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security

- **`MCP_ALLOWED_ROOTS` also limits symbol, graph and STDIO search answers.**
  Files outside the roots are left out of `/search`, `/symbol` and the `/graph`
  routes over HTTP, of `search_code`, `symbol_lookup` and `summarize_sample`
  over STDIO, and of searches with the Python client. This holds whether the
  repository was selected by path, name, ID or default.
  - Among symbols with the same name, the answer comes from those inside the
    roots. A symbol without a definition there is reported as not found.
  - A search limit counts files inside the roots, and so does `top_n` of
    `/graph/hotspots`. While roots are set, a text search always reads its first
    1000 hits, whether or not some of them are left out, and is slower for that.
    An allowed file that ranks lower can be missed.
  - Semantic search asks the vector store only for files inside the roots, so
    others take no places. A vector stored without the path of its file is left
    out.
  - `/graph/search` leaves out `score` while roots are set. The order of results
    can still depend on files outside the roots, because words are weighed over
    the whole index.
  - `/search/term/{term}/stats` counts only files inside the roots.
  - `/graph/initialize` leaves outside files out, and refuses a list that names
    one with 403 and the code `path_outside_allowed_roots`.
  - Not limited: a registered repository outside the roots can still be selected
    by name or ID, `reindex` and `write_summaries` still work on it, readiness
    details show the path where it is registered, and status totals count all
    its files. The Python client's `reindex` and `get_status` do not read the
    variable.

  Nothing changes when the variable is unset or empty. The same rules hold with
  `MCP_USE_SIMPLE_DISPATCHER=true`.
  **When upgrading:** the Python client did not read `MCP_ALLOWED_ROOTS` before.
  If it is set in your program's environment, `search_code` and `symbol_lookup`
  now leave out files outside it, and a repository outside it gives empty
  answers. The message of an empty answer then says that the variable is set.
- **Refresh tokens are sent in the request body.** `POST /api/v1/auth/refresh`
  and `/api/v1/auth/logout` now take `{"refresh_token": "..."}` as JSON.
  **When upgrading:** a client that still sends the token as a query parameter
  gets a 400 with the code `refresh_token_in_url` and has to be changed. Logging
  out without a refresh token still works, but a logout body that is not a JSON
  object, or has any other field, is now refused with 422 instead of ignored.
- **Sandbox workers start in isolated mode** (Consiliency/Code-Index-MCP#146).
  Plugin workers now run under `python -I` with a bootstrap that pins
  `mcp_server` and its submodules to the host's own package directory, instead
  of `python -m mcp_server.sandbox.worker_main`. That directory is only ever
  appended to `sys.path`, so neighbouring modules cannot shadow the standard
  library or installed packages. A top-level `mcp_server` in the working
  directory, on `PYTHONPATH` or in the user site can no longer replace the
  worker. Plugin modules reachable only through `PYTHONPATH` are no longer
  loaded.
- **Source code and search queries need a real key to go to a hosted model.**
  Summaries, embeddings, the Voyage and Cohere rerankers and TypeSafe decisions
  now treat a missing, empty or recognizable placeholder key, such as an example
  value from this repository, as no key, and send nothing to that model. Summary
  and OpenAI-compatible embedding endpoints work without a key only when the
  address is assumed to be your own: a loopback, private or Tailscale address, a
  name without a dot such as `ai`, a private suffix such as `.internal` or
  `.svc`, or any address not on the built-in list of hosted APIs under
  `MCP_DEPLOYMENT_PROFILE=fleet_local` or `standalone_local`. Those two profiles
  now also refuse embedding endpoints on that list, as they already did for
  summaries. The message names the setting to change, and semantic preflight
  reports the same refusal. **When upgrading:**
  - If your own model server has a public name and checks no key, set its key
    variable (`OPENAI_API_KEY` in the bundled `oss_high` profile) to any value
    that is not a placeholder. Until then its summaries and semantic search are
    off, and its summary requests are not passed to another provider.
  - If you use a local deployment profile with a hosted embedding API, set
    `SEMANTIC_EMBEDDING_BASE_URL` to your own server, or choose
    `MCP_DEPLOYMENT_PROFILE=commercial` with `MCP_ALLOW_COMMERCIAL_EGRESS=1`.
  - If you use Voyage, set a real `VOYAGE_API_KEY`, or point
    `VOYAGE_API_KEY_PATH` to a file that holds one.
  - If `CEREBRAS_API_KEY` or `ANTHROPIC_API_KEY` holds an example value, it now
    counts as unset. When no summary endpoint of your own answers, summaries go
    to the first of Cerebras, Anthropic and OpenAI with a real key, then to MCP
    client sampling. To keep source code away from hosted providers, remove
    their keys and set `MCP_DEPLOYMENT_PROFILE=fleet_local` or
    `standalone_local`.
- **An embedding endpoint gets only the key its profile names.** When a profile
  names a key variable other than `OPENAI_API_KEY` and that variable is empty,
  `OPENAI_API_KEY` is no longer sent instead. Your own server is then called
  without a real key, and a hosted API is refused with the name of the variable
  to set. A profile that names `OPENAI_API_KEY`, or no variable, works as before.
  In `SEMANTIC_PROFILES_JSON`, builds and preflight now take the address and the
  key name from one pair: `openai_api_base` with `openai_api_key_env` or, without
  that address, `embedding_api_base` with `embedding_api_key_env`. Semantic
  preflight asks only the summary endpoint that the profile gives to summaries,
  with the key that summaries use: the one the profile names for them, else
  `OPENAI_API_KEY`. It no longer falls back to the embedding key.
  **When upgrading:**
  - If a JSON profile names its address in one pair and its key only in the
    other, move the key name to the pair with the address. Until then the
    embedding endpoint is refused.
  - If a JSON profile names only `embedding_api_base`, that server is now used.
    Before, the address was ignored, and embeddings went to `OPENAI_API_BASE`,
    `OPENAI_BASE_URL` or `http://localhost:8001/v1`, in this order. To keep that
    server, enter its address in the profile. Then run `mcp-index repository sync
    --force-full` in either case, because a plain `sync` is not enough: every
    file is embedded again.
  - A profile that names a key but no address still uses `OPENAI_API_BASE`, and
    without it `http://localhost:8001/v1`. A key of its own (not
    `OPENAI_API_KEY`) is no longer sent to an address that only
    `OPENAI_BASE_URL` names: enter the address beside the key, or set
    `OPENAI_API_BASE`. Preflight now asks the same server as the build.
  - A profile file without a `summarization` section no longer makes preflight
    ask `http://ai:8002/v1`. Preflight reports that no summary endpoint is named;
    add `summarization.base_url` to have it checked.
- **Semantic profiles with a blank address, or with a server but no provider, are
  refused.** No hosted provider is used in their place, and the message names the
  setting to change.
  - An empty address variable, such as `SEMANTIC_ENRICHMENT_BASE_URL=`, counts as
    unset and gives the documented default. Before, summaries could go to the
    first hosted provider with a key. An empty `SEMANTIC_DEFAULT_PROFILE` also
    counts as unset, which means `oss_high`; it used to select the first profile
    of the file. The value `legacy-default` still selects that first profile,
    which is the Voyage profile `commercial_high` in the bundled file.
  - Any other address that a profile names but leaves blank is refused, such as
    `base_url: "${MY_SERVER}"` with that variable unset.
  - `summarization.base_url` in `SEMANTIC_PROFILES_JSON` was ignored. It is now
    refused unless `build_metadata.enrichment_api_base` has the same address.
    `summarization.api_key_env` is still ignored there: move the address, and the
    key name to `build_metadata.enrichment_api_key_env`.
  - A profile in a file that names its own server under `serving` but no
    `provider` was sent to Voyage. Add `provider: openai_compatible`. Only
    `serving.vllm.base_url` is used; an address under `serving.ollama` is
    ignored.
  - A JSON profile that is empty is refused too.
  - Not refused: a profile without a `summarization` section, or with plain
    `summarization: true`. It names no summary address, and
    `SEMANTIC_ENRICHMENT_BASE_URL` does not apply to it, so summaries go to a
    hosted provider if its key is set and the deployment profile allows it. To
    stop that, switch summaries off, or name your endpoint in
    `summarization.base_url` (in JSON: `build_metadata.enrichment_api_base`).
    In a profile file, plain `summarization: false` keeps the existing vectors of
    such a profile. `summarization: {enabled: false}` works too, but an existing
    index then has no semantic search until you run `mcp-index repository sync
    --force-full`.

  **When upgrading:**
  - If an address variable for summaries was set but empty, stored summaries are
    made again: run `mcp-index repository sync --force-full`. A plain `sync` is
    not enough.
  - If `SEMANTIC_EMBEDDING_BASE_URL` was set but empty, embeddings and queries
    went to `OPENAI_API_BASE` or, without it, to `http://localhost:8001/v1`. They
    now go to the address in the profile, which is `http://ai:8001/v1` in the
    bundled `oss_high`. To keep your server, set the variable to its address
    before the next index update and run `mcp-index repository sync
    --force-full`, which embeds every file again. A plain `sync` is not enough.
- **`scripts/run_e2e_retrieval_validation.py` keeps its keys apart.** The
  Fireworks key goes to `--fireworks-base` only, and `--local-openai-base` gets
  `--local-openai-key` or no real key. The script no longer takes the Fireworks
  key from `OPENAI_API_KEY`. **When upgrading:** set `FIREWORKS_API_KEY` or
  `--fireworks-api-key`.
- **The `.mcp-index` folder stays out of Git.** It now gets its own `.gitignore`
  that covers the whole folder. An existing folder gets it at the next sync, and
  a `.gitignore` that is already in the folder is kept. The STDIO server no
  longer adds lines to the `.gitignore` of your repository; lines that are there
  can stay. Files that Git already tracks stay tracked. `repository register`,
  `repository sync` and `mcp-index preflight` then show how to change that: run
  `git rm -r --cached .mcp-index` and commit. In a sparse checkout, add
  `--sparse`. The files stay on disk in this checkout only: other clones lose
  them when they pull the commit, and build their index with the next sync.
- **Keys go to child processes in the environment.**
  `scripts/run_mcp_vs_native_benchmark.py` and the launcher that
  `scripts/install-mcp-docker.sh` writes no longer put them on a command line.
  The same holds for `.mcp.json.docker` and the Docker templates in
  `.mcp.json.templates/`. **When upgrading:** run the installer again to update
  an existing launcher. In an existing `.mcp.json`, write
  `"-e", "VOYAGE_API_KEY"` in `args` and put the value in `env`.
- **Compose files publish fewer ports to the network.** The two development
  files under `docker/compose/development` now bind 8000, 8001, Redis (6379) and
  Redis Commander (8081) to `127.0.0.1`, as `docker-compose.yml` does.
  `docker-compose.production.yml` does the same for PostgreSQL (5432) and Redis
  (6379), the server's metrics (8001), Prometheus (9090), Grafana (3000) and Loki
  (3100), and `docker-compose.monitoring.yml` for Prometheus, Grafana,
  Alertmanager (9093) and the node exporter (9100). Ports 80, 443 and 8000 stay
  public. Both production files now need `GRAFANA_ADMIN_PASSWORD`; there is no
  built-in Grafana password. **When upgrading:**
  - To reach a port from another machine, use an SSH tunnel, or replace the list
    in an override file with `ports: !override`. A plain `ports:` list there is
    added to the original one, and the same port cannot be bound twice.
  - Set `GRAFANA_ADMIN_PASSWORD` in the environment or the `--env-file` of
    Compose; without it, neither file starts. Compose reads the variable for
    every command, so `down`, `ps` and `logs` may ask for it too, also for a
    stack that is already running. A Grafana volume that already exists keeps
    its old password: change it in Grafana.

### Added

- **List and retire Qdrant collections** (Consiliency/Code-Index-MCP#121).
  `mcp-index repository collections list` shows every collection on the Qdrant
  server with its point count, vector size and whether it is kept, a candidate
  for deletion or unknown. `mcp-index repository collections delete NAME...
  --yes` deletes exactly the named collections and reports what the server holds
  afterwards. Collections in use are refused, and unknown ones need
  `--include-unknown`. Builds and index retention now record which machine
  created a collection. Only one that this machine created and retired becomes a
  candidate; older ones, including all those of 1.6.0, show as unknown. The
  collection that a full rebuild replaced can be deleted once retention has
  removed the old generation. After an upgrade from an older chunker or schema,
  a quarantined copy of the old index keeps it as well; the output names that
  file and what to do with it. Deleting a collection also clears its entries
  from the live index's list of vectors to delete.
- **Write summaries before a semantic build** (Consiliency/Code-Index-MCP#121).
  `mcp-index repository summarize REPO` stores missing summaries in the published
  index. `--limit` and `--max-seconds` bound a run, and the next run continues.
  The next `mcp-index repository sync --force-full` reuses them.
  `SEMANTIC_SUMMARY_PASS_BUDGET` sets how many summary passes one build may make
  (default 8, 0 for no limit).
- **Optional role ranking and summary decisions, off by default.** `search_code`
  and the Python client accept `role` (`defines`, `calls`, `tests` or `config`).
  It is used only with `RERANKER_TYPE=role-decision` and
  `MCP_ROLE_DECISIONS` set to `enforce` or `shadow`. With
  `MCP_SUMMARY_DECISIONS=enforce`, simple Python code is described locally,
  without a model. The `shadow` mode of either can send source code to TypeSafe
  AI. It needs `MCP_DEPLOYMENT_PROFILE=commercial`,
  `MCP_ALLOW_COMMERCIAL_EGRESS=1` and `TYPESAFE_API_KEY`. See
  `docs/SUPPORT_MATRIX.md`.
- **Time limits for large repositories** (Consiliency/Code-Index-MCP#112). In a
  build, copying the index fails only after 120 seconds without progress
  (`MCP_INDEX_SNAPSHOT_STALL_SECONDS`), not after 30 seconds in total. Each Git
  command that reads or checks the commit may take 300 seconds
  (`MCP_INDEX_GIT_TIMEOUT_SECONDS`).
- **Semantic canary** (Consiliency/Code-Index-MCP#113).
  `scripts/semantic_canary.py` checks semantic search end to end against a Qdrant
  server that needs a key. `--base-profile oss_high` tests that bundled profile
  with its own summary limit. `--failure-log` keeps the
  server log of a failed run in a private file. The canary runs the installation
  it was started from, not another version on `PATH`.

### Changed

- **Python 3.14 is required** (was 3.12). On Python 3.12 or 3.13, pip installs
  1.6.0 instead. The container images and the devcontainer use 3.14 too.
- **Search keeps working while an index is built**
  (Consiliency/Code-Index-MCP#145). `search_code` and `symbol_lookup` answer from
  the published index while a build for the checked-out commit runs, if that
  index was healthy and no tracked file is edited. Before, they refused every
  query until the build ended. If the published index is for an older commit, the
  answer carries `readiness` with `stale_commit` and a `note`; the HTTP gateway
  still refuses then. Readiness has a new `rebuild` object. During such a build,
  `write_summaries`, and `summarize_sample` with `persist: true`, are refused, with
  `rebuild_in_progress` if the index is `ready`.
- **Conflicting search options are refused.** `semantic` together with `fuzzy`
  returns `semantic_mode_conflict` in `search_code` and the Python client. Gateway
  `/search` answers `400` to `semantic=true` with `mode=hybrid`, `bm25` or
  `fuzzy`, to an unknown `mode`, and to `file_path`, `symbol_type` or `offset`.
  Hybrid search is text-only: use `mode=semantic` for semantic search. Turning on
  the semantic part of hybrid search with `PUT /search/config/methods` returns
  `409`.
- **An unknown tool name is a JSON-RPC error.** The STDIO server answers `-32602`
  with the available tools in `data`, not a tool result.
- **Language plugins no longer write vector collections of their own**, such as
  `code-embeddings-python` (Consiliency/Code-Index-MCP#121). Semantic search uses
  only the collection of the published index. If no other project uses the old
  ones, delete them by name with `mcp-index repository collections delete NAME...
  --yes --include-unknown`.
- **Gateway search maintenance targets one repository**
  (Consiliency/Code-Index-MCP#165). `POST /search/optimize` and
  `POST /search/rebuild` now select a repository as `/search` does and change
  only its published index, in one transaction under the writer lock. They also
  drop this gateway's cached `/search` and `/symbol` results for it. They return
  `409` instead of reporting success when a rebuild, another writer or a replaced
  index file would lose the change. Its `code` names the reason, such as
  `writer_busy`, `rebuild_in_progress`, `registry_unreadable` or a readiness code;
  `generation_changed` can also mean that the repository was unregistered or
  marked stale. Once any repository is registered, or when the registry cannot be
  read at startup, a call that selects no ready repository returns `503` with
  `remediation`; it no longer changes the startup index.
- **BAML 0.28.0.** The Python bridge, generator and checked-in SDK now use
  0.28.0. Generated summarization functions are async by default. Run recording
  remains off unless explicitly enabled through `MCP_BAML_TELEMETRY`.
- **treesitter-chunker 8.x** (`treesitter-chunker>=8,<9`, locked 8.0.0). It needs
  exactly `tree-sitter-language-pack==1.20.0`. Indexes are stamped
  `treesitter_chunk_id_v8`. An index built with 7.x or older reports
  `scheme_mismatch`, fails closed and needs one full rebuild: run `mcp-index
  repository sync`, or the `reindex` tool. With semantic search on, it also
  embeds every file again. A server or watch of this version starts that rebuild
  by itself, at the next commit or saved file; stop those of the old version
  first, because they would rebuild the index in their own format. A summary
  written with chunker 6 or 7 (1.5.0 and later) is kept if its file, the
  semantic profile, and the summary endpoint and model are unchanged. Export the
  same settings for a text-only rebuild too, or the summaries are dropped; a
  warning then says how many, and why. Older
  archives are refused; publish them again. Chunk ids, spans and lines are
  unchanged for the text the indexer passes (it reads sources with universal
  newlines). Recorded calls change: a Python decorator call is listed once
  instead of twice, and JavaScript and TypeScript list the outer call of
  `f()()`. Calls are part of the embedding text, so those chunks get new
  vectors. Files with lone CR line endings now report real line numbers where a
  path chunks the file's raw bytes (the semantic indexer and the cross-reference
  graph). See `BREAKING-CHANGES.md`.
- **`mcp-index grammars prefetch` first caches the verified parser bundle.** It
  runs treesitter-chunker 8's prewarm before the language pack's own prefetch:
  the pinned release manifest and the platform archive are checked by size and
  SHA-256 under one deadline (`--prewarm-deadline`, 300 seconds by default).
  HTTP 5xx, 408 and 429 and lost connections are retried within it, as before; a
  wrong checksum is not, nor a transfer that ends early without an error. Then
  the grammars are extracted from that archive with no further download. A
  bundle that cannot be verified fails the command instead of falling back to
  the pack's first-use download. A cache that already holds the bundle verifies
  offline. Neither the cache folder nor a folder above it may be group- or
  world-writable, except sticky ones above it such as `/tmp`. `--no-prewarm`
  restores the old behaviour for a platform without a verified bundle. Image
  builds, CI, the release smoke and the pilot all go through this command.
- **One file that cannot be parsed no longer blocks the index**
  (Consiliency/Code-Index-MCP#208). Markdown with about 2,000 nested `>`
  characters is one example. Before, such a file failed the whole build, and every
  later commit too until the file changed. Now the index is published, and that
  file is kept as plain text, found by text search but without chunks and vectors.
  - The index counts as `degraded`. `get_status`, `search_code` and
    `symbol_lookup` list the file under `coverage.incomplete_files`, with a `note`
    in answers, empty ones too. A successful `symbol_lookup` now carries
    `coverage` and `note` as well, also for a missing grammar.
  - HTTP `/search`, `/symbol` and `/graph/search` have a new response header
    `X-Index-Coverage` with the same facts, also for a missing grammar. The body
    is unchanged.
  - `mcp-index repository status` names the gap and the files, and no longer
    suggests publishing artifacts of such an index. `repository sync` names them
    too, also when the index is already up to date.
  - A plugin may fail on at most 5 files of the whole index. With more, the build
    still fails, and `search_code` and `get_status` now say why. So does the first
    build of an index if a plugin fails on all of its files and has more than one.
    Timeouts and worker, memory, disk and import errors of a plugin fail the build
    as before.
  - The file is tried again when it changes, on a full rebuild and once after an
    upgrade of this package, Python or a parser package.
  - Files whose chunks could not be made were stored without notice before. They
    are listed now, but do not count towards the limit.
  - An index with such a file is not uploaded as an artifact.
  - **Rollback note:** the files are recorded in the same `grammar_degradation`
    marker as the left-out languages below. 1.6.0 and older ignore it and serve
    the index as complete until its next rebuild. Such a rebuild fails on the file
    again.
- **Per-language degradation when a tree-sitter grammar is unavailable**
  (Consiliency/Code-Index-MCP#117). Staged full and incremental builds leave a
  language whose grammar cannot load offline out of the generation whole and
  publish the other languages, instead of failing the whole repository.
  Readiness stays `ready` and gains an additive `coverage` object; while it is
  `degraded`, `search_code` returns its envelope with `coverage`, and
  `symbol_lookup` not-found responses carry it. A degraded generation is never
  uploaded as an artifact. Once the grammars load, the next sync or ref-poller
  tick indexes only the left-out languages' files, leaving every other
  language's chunk ids unchanged. Hosts with every grammar prefetched are
  unaffected.
- A missing `tsx` grammar no longer lets `.tsx` files parse with the
  TypeScript grammar, and a missing `javascript` grammar is reported as
  `grammar_unavailable` for `.ts` files instead of an unrelated plugin error.
- **Rollback note:** the left-out languages are recorded in the generation's
  `grammar_degradation` index-config marker. Binaries older than this change
  ignore the marker and serve a degraded generation as complete until its next
  rebuild.
- **PMCP pilot binds pmcp 3.0.3** (Consiliency/Code-Index-MCP#133, was 2.7.3).
  Its launcher binder accepts a deployed release that was later archived behind
  a symlink. Re-run `prepare` for existing pilot roots; the delivered offline
  and rehearsal acceptance re-run is still pending.
- **PMCP pilot Qdrant ports** (Consiliency/Code-Index-MCP#138). Rehearsal and
  live take `--qdrant-http-port` and `--qdrant-grpc-port`. Unset ports default
  to free ephemeral ports, so `--qdrant-network host` no longer binds the
  stock gRPC port 6334. A taken port refuses before any container starts.
- **Startup index download.** The gateway's automatic download now makes the
  same checks as `mcp-index artifact`. With strict compatibility, which is the
  default, it then also requires an exact schema and embedding model match. It
  only creates a first index and never changes an existing `.mcp-index` folder.
  Unsigned artifacts are refused unless `MCP_ATTESTATION_MODE` allows them,
  `origin` must be on `github.com`, and `ARTIFACT_PROVIDER` no longer applies to
  this download. With default settings it accepts text-only archives made by
  the current exporter: the required schema now defaults to the one this
  version writes, and an explicit `INDEX_SCHEMA_VERSION` still decides. An
  archive that names another embedding model, or that contains embeddings, is
  refused at startup. The download needs a known default branch; if there is
  none, the message names the command that sets it. `/search` answers `503`
  until the repository is registered: run `mcp-index repository register .` and
  `mcp-index repository sync`. The gateway also no longer fails to start when
  a compatible index has no manifest file.
- **Required index schema.** At startup the gateway now expects the current
  index schema by default, not schema 2. It accepts a current index, and refuses
  one with schema 2 instead of upgrading it when it is opened. To rebuild,
  register the repository and run `mcp-index repository sync --force-full`. If
  you set `INDEX_SCHEMA_VERSION` and have embeddings, keep it: removing it can
  change the fingerprint of semantic profiles without a chunk schema version of
  their own, and their embeddings would no longer match.
- **`--rebuild-on-schema-mismatch` has no effect.** `mcp-index stdio` and
  `mcp-index serve` still accept it, and print the command to use instead:
  `mcp-index repository sync --force-full`.
- **`.env.native` no longer turns on cross-repository search.** Set
  `MCP_ENABLE_MULTI_REPO=true` to get it back.
- **No log file in the current folder.** STDIO servers, the gateway and the
  Python client no longer create `mcp_server.log` there. They log to stderr, and
  also to a file when `MCP_LOG_FILE` is set. That variable had no effect before;
  now a path that cannot be written stops startup, and the error names the
  setting and the path.
- **`scripts/setup_environment.py` leaves tracked files alone.** `--native`
  writes to the ignored `.env.local`, keeps an existing one, and leaves out keys
  already set in `.env`. `--docker` no longer rewrites the tracked
  `.env.docker`.
- **Release preparation checks the changelog.** It refuses a release whose
  version has no section, or that leaves entries under `[Unreleased]`.
- **Requests for your own model server stay on it.** Summary, embedding and
  preflight requests for an endpoint treated as your own now go only to the host
  you configured. A redirect to another host is an error that names the setting
  to change, and no other provider receives the text instead. Model requests also
  connect directly, without `HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY`. Hosted
  endpoints keep proxy support. The Qdrant checks refuse a redirect to another
  host in the same way, and still use the proxy variables. **When upgrading:** if
  your own server is reachable only through a proxy, give this machine a direct
  route first.
- **Refusals say why.** When a semantic search is refused because of a redirect
  or a missing key, `search_code`, gateway `/search` and the Python client now
  return the reason in `details`, with the setting to change. Other failures
  keep the general message. A failed semantic repair does the same for a redirect
  or a missing model key. If `SEMANTIC_PROFILES_JSON` sets the model address,
  refusals name it instead of variables that have no effect there.
- **`mcp-index preflight` checks the index it reports on.** It now warns when a
  registered repository is not ready, and when the gateway would refuse an
  unregistered index at startup because of its schema. Where a rebuild
  repairs the index, it names the command. It does not change the index itself.
- **One order for env files.** The CLI, both servers and the Python client read
  `.env.local`, `.env` and `.env.native` from the checkout root; exported
  variables win. `MCP_REPO_REGISTRY` in one of them now applies to every
  command, and a relative path starts at the checkout root. If your repositories
  look unregistered after upgrading, look for it in all three files:
  `setup_environment.py --native` in 1.6.0 wrote it to `.env.native`. If the
  pull stops at that file, move your own lines to `.env.local`, without
  `MCP_REPO_REGISTRY`, and run `git checkout .env.native`.
- **The STDIO server no longer reads a `.env` in or above the folder it is
  installed in.** Only the files in the root of a source checkout count; no
  setting in any other `.env` applies any more. Check `MCP_CLIENT_SECRET` first:
  without it, the server runs with its tool guard off. For an installed package,
  set real environment variables, for example in the `env` block of your MCP
  client.
- **`.mcp.json` and `.mcp.json.backup` are no longer tracked.** Pulling deletes
  unchanged copies and stops if you changed either file. First copy both to a
  folder outside the checkout, run `git checkout .mcp.json .mcp.json.backup`,
  pull, and put your `.mcp.json` back. Keep the copy: checking out an older
  commit replaces both files without a warning, and returning deletes them.
- **The setup scripts keep every earlier `.mcp.json`.** They number further
  copies instead of replacing the first. They no longer offer the Docker
  sidecar, which could not index or search, or steps for semantic search that
  did not turn it on. New configurations no longer set `MCP_REPO_REGISTRY`, so
  the server sees what `mcp-index repository register` adds. If your existing
  `.mcp.json` sets it, remove that line or register with the same value.
- **`mcp-index repository watch --all --daemon` also builds missed commits**
  (Consiliency/Code-Index-MCP#194). It builds a commit made while it was not
  running, retries a failed build after one minute and then at growing intervals
  of up to 30 minutes, and builds registered repositories that have no index
  yet. With semantic search on, those builds use the configured models; set
  `SEMANTIC_SEARCH_ENABLED=false` for the watch to avoid that. Ctrl+C stops a
  running build and keeps the published index, so the next sync indexes only the
  changes. With semantic search on, it first waits for the model call under way,
  up to its time limit. If the stopped build was for a new commit, searches are
  refused until that commit is indexed.
- **Qdrant autostart no longer starts a container that cannot help.** With a
  missing or unusable key, or a server that refuses the key, it says so at once.
- **A gateway that cannot read its registry** searches the startup index only if
  it was downloaded for the commit that is checked out. Otherwise it answers
  `503`.
- **The Codex launcher loads settings like everything else.** Run
  `codex-setup.sh` again to get the new `start-mcp-server.sh`: exported
  variables win, then `.env.local`, `.env` and `.env.native` in the checkout
  root, also for `HOST`, `PORT` and `LOG_LEVEL`. Image builds no longer copy
  `.env` files into an image: pass settings with `-e` or `--env-file`, and the
  key as `VOYAGE_API_KEY`.
- **New native `.mcp.json` files do not name `VOYAGE_API_KEY`.** The empty entry
  hid a key in the checkout's `.env`. In an existing file, remove the line. If
  your client does not pass exported variables to servers, put the key in `.env`
  or in the `env` block.
- **Error answers in JSON stay valid JSON** when the gateway shortens them, and
  logs of the cache and the GitHub commands follow the same rules. Summaries
  made through a model address that contains a user name, password or query are
  written once more.

### Removed

- Deleted the legacy `scripts/patch_mcp_server.py` and the two servers it
  generated, `scripts/cli/mcp_server_cli_patched.py` and
  `scripts/cli/mcp_server_bm25.py` (Consiliency/Code-Index-MCP#134). They were
  never ported to the `mcp` 2.x SDK, were not shipped in the wheel, and the
  patched server imported a module that does not exist. The supported STDIO
  server is unchanged (`python -m mcp_server.cli stdio`).
- Unused configuration backups and old test scripts are removed.
- `Dockerfile.standard` and `Dockerfile.full` are removed (Consiliency/Code-Index-MCP#208).
  They copied files that are not in the repository, so they could not be built. The
  published image does not use them.

### Fixed

- **One long Markdown file no longer stops the index of a whole repository**
  (Consiliency/Code-Index-MCP#228). Every section held the whole rest of its file,
  so the result grew with the square of the number of headings: 55 KB with 600
  headings exceeded the 16 MiB of a sandbox message, and no index was left. A section
  now ends where the next one of the same or a higher level starts. The chunks of a
  section are its heading and its text up to the next heading, so they no longer hold
  the text of other sections. A heading without text is in the chunk of the text after
  it. A long list or code block is split between lines instead of between sentences.
  Many files get fewer chunks. Files in an existing index change only when they are
  read again, or all at once with `mcp-index repository sync --force-full`. With
  semantic search on, most Markdown chunks then need a new summary, one sync makes
  only a limited number of them, and semantic search stays off until the rest are
  done. To do all at once, set `SEMANTIC_SUMMARY_PASS_BUDGET=0` and raise
  `SEMANTIC_STAGE_TIMEOUT_SECONDS` for that sync, or run `mcp-index repository
  summarize REPO` after it and then sync again, with the same higher time limit if
  there is much to embed.
- **Large repositories no longer fail at the sandbox's CPU limit**
  (Consiliency/Code-Index-MCP#222). One worker reads all files of a language, and
  the system counted its 30 CPU seconds over all of them. A build that needed more
  for one language, such as django's, stopped with `WorkerExited: worker output
  closed` and left no index. The host now replaces a worker between two requests
  once it has used a third of the limit. The limit itself is unchanged, and a
  request that reaches it alone is still ended; on Linux the error then names the
  limit. In a build, the time limit of 20 seconds per file usually comes first.
  The same holds for the updates and lookups of a long-running server.
- **The chunks of a Markdown file no longer depend on the files read before it**
  (Consiliency/Code-Index-MCP#222). The plugin adapts the chunk size to the length
  of a file, but started from the sizes of the file before. Now every file starts
  from the base sizes (500 and 100 tokens by default). Mainly files between 2,000
  and 10,000 tokens change: they get fewer, larger chunks where the smaller sizes
  of a short file had stayed in place, and more, smaller ones after a long file.
  Text before the first heading gets a chunk of its own only if it has the minimum
  size of its file. Files in an existing index change only when they are read again.
- **TypeScript repositories with a `tsconfig.json` are indexed**
  (Consiliency/Code-Index-MCP#225). With the sandbox on, `mcp-index repository
  sync` failed with `No plugin for src/a.ts` as soon as a folder above a file had a
  `tsconfig.json`, and no index was left. Without the sandbox it failed for files
  that `include` or `exclude` left out, and for many that they cover, such as
  `src/a.ts` with `"include": ["src"]`.
  - The settings no longer decide what is indexed. `.ts` and `.tsx` files are
    chosen like those of any other language, by extension, Git and the ignore
    rules, so tests and scripts that the compiler does not build are found too.
  - The TypeScript plugin does not open `tsconfig.json` while indexing, so a
    broken one, or one that extends an npm package, does no harm. Path mappings
    were not used for the index before, and still are not.
  - `.mts` and `.cts` files are still not indexed.
- **`symbol_lookup` finds C++ names in `.h` files, in unnamed namespaces and in
  `extern "C"` blocks** (Consiliency/Code-Index-MCP#231). `.h` files were always read
  as C, so most classes, methods and templates of a C++ header were missing, and words
  such as `class` or an export macro were stored as names instead. In `.cpp` and `.hpp`
  files, everything inside an unnamed namespace, an `extern "C"` block or an `#if` block
  was missing.
  - A `.h` file is now read as C++ if its own text has C++ that no C header has, outside
    comments, texts and preprocessor lines. Other files do not matter, so a full build
    and a sync give the same answer. C headers and Objective-C headers are read as before,
    also in C++ projects.
  - **A C++ header now has the language `cpp`.** Results name it so, and a search that
    filters by language finds it with `cpp` and no longer with `c`.
  - Nested types, enums and aliases inside classes, unions, operators, fields and methods
    that are only declared are found too.
  - If a name is only declared or passed on (`using Foo = ns::Foo;`) in one file and
    defined in another, the answer is the definition.
  - `void Foo::run() {}` outside the class is now the method `ns::Foo::run`. Earlier
    versions stored the function `ns::run`, and that name is no longer found. `run` and
    `Foo::run` are.
  - Words in capitals before a name, such as `class FOO_API Foo` or a line with only
    `FOO_NAMESPACE_BEGIN`, no longer hide what follows.
  - Still missing: what the C++ grammar cannot parse, such as some classes with an `#if`
    in the middle of an expression; functions that a C header only declares; C unions.
    If the grammar loses its place inside a large class, later members are found by their
    simple name, as functions.
  - C files now need the C++ grammar too. `mcp-index grammars prefetch` gets it. Without
    it, C files are left out and reported as degraded, as with any missing grammar.
  - **When upgrading**, run `mcp-index repository sync`. It reads the C++ files and all
    `.h` files of an older index again, in the same way as the files of the languages in
    the entry for Rust, Swift, Kotlin and C# below. Headers that are now C++ get new
    chunks, so their summaries and embeddings are made again if those are enabled.
- **`symbol_lookup` finds Dart types, functions and members, and a large generated Dart
  file no longer stops the build** (Consiliency/Code-Index-MCP#232). The names come from
  the syntax tree and no longer from a text search, whose time grew with the square of
  the file size.
  - Found by simple name, with the line of the name: classes with any modifier, mixins,
    enums, extensions, extension types, typedefs, functions, methods, getters, setters,
    operators, constructors, fields and top-level variables. `Shape.area` works too.
    Where a name is used more than once, a top-level one comes before a member.
  - The unnamed constructor is `Shape.Shape`, and `Shape` gives the class. A named one is
    found as `square` and `Shape.square`.
  - Words in comments and texts, calls, keywords and local variables are no symbols any
    more.
  - Some kinds changed. `main_function` and `private_function` are `function`. A class
    that extends `State` is a `state`, no longer a `widget`. A class is a `widget` only if
    the name of the type it extends ends with `Widget`: one that extends `HookWidgetBase`
    is a `class`. Only `initState` and `dispose` of a widget or a `State` are a
    `lifecycle_method`, and only their `build` is a `build_method`. Others, such as
    `initData`, are a `method`.
  - An extension without a name is no symbol. It was called `ExtensionOn` and its type.
  - With semantic search on and the plugin sandbox off, Dart files are indexed too. The
    plugin for this case could not start.
  - Enum constants, the field of an extension type, and the constructor and fields in a
    Dart 3.13 class header are no symbols. Their text is searched.
  - **When upgrading**, run `mcp-index repository sync`. It reads the Dart files of an
    older index again, in the same way as the files of the languages in the next entries.
- **Java projects are indexed, and Java names are found** (Consiliency/Code-Index-MCP#227).
  Records, switch expressions, text blocks and `module-info.java` stopped a build, and
  so did a comment with many blanks before a `;` in some files. The names now come from
  the syntax tree and no longer from `javalang` or a text search.
  - `symbol_lookup` finds classes, interfaces, enums, records, annotation types,
    methods and fields by their simple name, with the line of the name. Before, a type
    was found only with its package. `a.Foo` still works, and `Outer.Inner`,
    `Foo.method` and `a.Foo.method` work too.
  - A nested type is now `a.Outer.Inner`. Earlier versions called it `a.Inner`, and that
    name is no longer found.
  - A constructor has the name of its type, so `Foo` gives the type; `Foo.Foo` gives the
    constructor.
  - What is declared inside a method, an anonymous class or the body of an enum constant
    is found by its simple name only.
  - Words in comments, texts and calls are no methods any more.
  - Enum constants, record components and modules are no symbols, as before. Their text
    is searched.
  - Java still needs the `java` extra. Without it, Java files are not indexed; see the
    next entry.
  - **When upgrading**, run `mcp-index repository sync` with the `java` extra installed.
    It reads the Java files of an older index again, in the same way as the files of the
    languages in the entry after the next one.
- **Java files no longer leave an index without a notice, and builds work with the
  sandbox switched off** (Consiliency/Code-Index-MCP#233).
  - Without the `java` extra, for example after an `uv sync` that did not name it, the
    sync after the next commit failed with "Staged source paths or content hashes
    differ". The one after that removed all Java files without a word, and they stayed
    away when the extra was back.
  - Now a build leaves the Java files out and says so, as for a missing grammar: the sync
    counts them, names up to five and says what to install, and the status and the
    answers report `coverage` as `degraded` with `missing_extras`. Old Java rows are
    removed and not kept, because they would soon be out of date. A repository with only
    Java files is refused, and its previous index stays.
  - Once the extra is installed, the next `mcp-index repository sync` indexes the files,
    without a new commit. A running server does it by itself. If that fails, it tries
    again after a wait. If it was killed in the middle, run the sync yourself.
  - With `MCP_PLUGIN_SANDBOX_DISABLE=1`, a build failed as soon as a repository had a
    JavaScript, Markdown or plain text file. Now it works, and the files that the sandbox
    also reads get the same symbols, chunks and text as with it, unless a variable such
    as `MARKDOWN_MAX_CHUNK_TOKENS` is set, which sandbox workers do not see.
    `SEMANTIC_SEARCH_ENABLED=true` no longer replaces some plugins by simpler ones, and Go
    symbols no longer get the package and imports of files read before them.
    A plugin that does not load now stops the build instead of being replaced.
  - Plain text and 31 more languages are indexed only without the sandbox, as before. When
    you switch it on again, the sync after the next commit removes these files and names
    some of them; before, it failed.
  - **When upgrading**: if an earlier version has already dropped the Java files, the
    index still reports itself as complete until the next commit. Install the extra. The
    files come back with that commit, or at once with
    `mcp-index repository sync --force-full`.
- **`symbol_lookup` finds Rust, Swift and Kotlin types by name, and C# names with
  other than English letters** (Consiliency/Code-Index-MCP#218). Most of these
  types were stored under the name of a syntax node, such as `struct_item` or
  `class_declaration`. The name and kind now come from the syntax tree, except for
  Swift actors, property wrappers and result builders that only the text search of
  the Swift plugin finds.
  - This covers types: Rust `struct`, `enum`, `union`, `trait` and `type`; Swift
    `struct`, `class`, `enum`, `actor` and `protocol`; Kotlin classes, interfaces,
    enums and objects. Modules, constants, macros, properties and companion
    objects are still no symbols: many have the name of a function (`mod parse;`
    and `fn parse`) and would hide it.
  - To keep them from hiding an outer type, types newly found inside a function
    are no symbols either, nor is a Rust `type` inside an `impl` or a `trait`.
  - Rust functions now have the kind `function`, not `function_item`.
  - A Rust `impl` block and a Swift `extension` have no entry of their own, so
    looking up `Foo` gives the type. Their methods are still found.
  - No language stores a node type as a name any more. A declaration without a
    name has no symbol; its text is still searched. Go `const`, `var` and alias
    declarations lose such an entry too. In an existing index the old Go entries
    stay until the file changes or the index is fully rebuilt.
  - Kotlin: a name such as `計算する` is stored whole, not as `する`. The Kotlin
    grammar knows no Chinese characters and no Korean syllables, so a function or
    type whose name has no other letters is still missing. With such
    characters in the name, most extension functions (`fun String.計算する()`) and
    `suspend` functions outside a class are missing too.
  - C#: a type, method, property, field or event such as `Größe` or `Öffnen` is
    found in the same forms of declaration as one with an English name. A form
    that is not recognized yet, such as an expression-bodied method, is still
    missing with any name.
  - C#: `class Foo { ... }` no longer adds a property `Foo`, and a list of base
    types no longer adds one for its last type. Such an entry often came before
    the real type in the answer. Members now have the line of their name, not that
    of a blank line or an attribute above it.
  - **When upgrading** an index that an earlier development version built with
    treesitter-chunker 8: it stays in use, but reports `coverage` as `degraded`
    with `old_name_file_count`, and is not uploaded as an artifact. Run
    `mcp-index repository sync`. A running server does it by itself, but not after
    a failed or interrupted build. The sync reads only the Rust, Swift, Kotlin and
    C# files again; after a failed build it rebuilds the whole index. Summaries are
    kept. With semantic search on, the files that are read again are embedded
    again; if the embedding provider fails during this update, all files are
    embedded again later. An index of 1.6.0 or older needs one full rebuild in any
    case, because of treesitter-chunker 8.
- **The HTTP server starts with a working `GITHUB_TOKEN`.** The start-up check
  compared fine-grained permission names with the classic scopes that GitHub
  reports, so it stopped the server for every real token.
  - The classic scope `repo` now covers everything the server needs. A classic
    token that reports other scopes without `repo` still stops the server, as
    does a token that GitHub rejects. A token that contains a space, a control
    character such as a line break, or a character outside ASCII stops the server
    too, and is not sent.
  - If GitHub reports no scopes, the server warns and starts, unless
    `MCP_REQUIRE_TOKEN_SCOPES=1`. That is so for fine-grained and app tokens, for
    a classic token without any scope, and when GitHub cannot be asked or does
    not answer, for example because of a wrong proxy setting. The check now takes
    10 seconds at most.
  - Spaces and line breaks around the token are ignored, and an empty
    `GITHUB_TOKEN` counts as unset.
- **Health details for administrators.** `/health/detailed` and
  `/health/{component}` refused every account. Administrators can read them now;
  other accounts still get 403.
- **Version and account details over HTTP.** `/status` and the build information
  in `/metrics` report the package version. `/api/v1/auth/me` returns the
  account's own email address, creation time and last login.
- **`summarization.enabled: false` in a semantic profile takes effect.** No code
  of a repository then goes to a summary model for that profile, whether from a
  build, the watcher, `write_summaries`, `summarize_sample` or `mcp-index
  repository summarize`. Status and refusals say that the profile switches
  summaries off. Stored summaries and vectors are kept, so a complete index stays
  searchable. This holds for a profile that already has settings under
  `summarization`; for others see "Not refused" above. Semantic search needs a summary of every chunk: once new or changed
  code is indexed, it is unavailable until you set the value to `true` or remove
  it. A value that is neither true nor false counts as off. An `enabled:` with
  nothing after it counts as missing, so summaries stay on.
  `summarization: false` means the same as `enabled: false`, but in a profile
  file it also removes an endpoint named there, which is part of the identity of the
  vectors. The summaries are kept, but every file has to be embedded again: run
  `mcp-index repository sync --force-full`, because a plain `sync` is not enough.
  Prefer `enabled: false` beside the other settings.
- **`enabled: false` on a semantic profile takes effect.** Nothing is sent to the
  summary or embedding model of that profile. If it is the one in use, semantic
  search is unavailable and status names the profile; text search goes on. The
  next index update then drops its vectors and keeps the summaries of unchanged
  code. After you switch the profile on again, the next `mcp-index repository
  sync` embeds all files again. If only summaries should stop, use
  `summarization.enabled: false`, which keeps the vectors. An `enabled:` with
  nothing after it counts as missing, so the profile stays on. **When
  upgrading:** in `SEMANTIC_PROFILES_JSON` the key was ignored, so check that no
  profile in use says `false`. An index that was built with such a key, for a
  profile or its summaries, keeps its vectors. If you change an old `false` to
  `true` before the first index update after the upgrade, run `mcp-index
  repository sync --force-full`: every file is then embedded again, and a plain
  `sync` is not enough.
- **Profile IDs in a profile file may be numbers, `yes` or `no`.** An ID that YAML
  does not read as text now has the same settings and switches everywhere. Two
  profiles with the same ID are refused, and a profile that is not defined is
  refused instead of using a hosted provider. The ID is the text of the value
  that YAML reads: `no` is `False` and `1.50` is `1.5`. Quote the ID to avoid
  such surprises. **When upgrading:** a profile with such an ID now uses its own
  summary settings, so its stored summaries are made again: run `mcp-index
  repository sync --force-full`. A plain `sync` is not enough.
- **Blank fields in a profile file count as missing.** A blank `api_key_env`,
  model name, `distance`, `collection` or `chunk_schema_version` was read as the
  text `None`. Where such a profile worked, its summaries or vectors have to be
  made again once: run `mcp-index repository sync --force-full`, because a plain
  `sync` is not enough. A blank address or `provider` is refused instead.
- **`mcp-index setup semantic --profile` reports a profile that cannot be used.**
  For one that is switched off or not defined it now prints its normal report,
  also with `--json`. It also checks a usable profile while the default one is
  switched off.
- **Imported history no longer blocks semantic search.** Semantic readiness
  counts source chunks only. Documents from `mcp-index history ingest` are found
  by text search and never had vectors to wait for. `mcp-index repository
  summarize` and `write_summaries` therefore no longer summarize them.
- **Java plugin.** Resolving an import and analyzing the impact of files that use
  each other no longer fail with a recursion error. A class import resolves to
  the file of that class, a nested class to the file that contains it. If main and
  test code have a file for the same class, the main file is used.
  `MCP_SKIP_PLUGIN_PREINDEX=true` is respected.
- **Repeated SIGTERM during STDIO shutdown** (Consiliency/Code-Index-MCP#161).
  A second SIGTERM could kill the standalone server with exit code -15 after
  its cleanup had finished. The CLI now handles SIGTERM until the process
  exits. An exit still running 15 seconds after a SIGTERM shutdown has cleaned
  up, or 10 seconds into interpreter teardown, is ended by SIGALRM. As PID 1
  in a container, where Linux discards that signal, it exits with status 1,
  unless an exit hook in a native library hangs.
- **`search_code` lists a complete output schema.** The branch that describes
  search errors now states that it is an object, as every other branch does.
  Accepted payloads are unchanged.
- **`search_code` names its path refusal again.** Its description says that a
  repository path outside `MCP_ALLOWED_ROOTS` returns
  `path_outside_allowed_roots`. The behavior is unchanged.
- **Batch summaries need a Cerebras key.** The BAML batch path now refuses
  before building a request when `CEREBRAS_API_KEY` is missing or blank, then
  falls back to summarizing chunk by chunk. Previously a host with only another
  provider configured sent file content to Cerebras with an empty credential.
- **Tests never use inherited provider keys.** The suite removes them before
  collection. An unmarked test fails if its own process attempts an external
  connection through Python's `socket` module, or calls a native BAML function
  that is not known to be offline. Other native clients, such as the tree-sitter
  grammar downloader, are not seen. Child processes lose the keys but are not
  checked. Live provider tests need the `live_provider` marker and
  `RUN_REAL_WORLD_TESTS=1`.
- **The file watcher's queue is bounded** (Consiliency/Code-Index-MCP#160). Each
  repository's watcher holds at most 4,096 pending changes, one per path, and
  listens only for create, modify, delete and move events. Previously the queue
  had no limit, and reading ignore files for each event raised further events,
  so memory kept growing after file churn stopped. Changes that arrive during a
  reconciliation now become one follow-up. When the limit is passed, the
  watcher drops its backlog and the sweep thread compares that repository with
  its index, at least 30 seconds after the last such comparison ended. Moving a
  file into or out of an excluded folder is now reconciled. `watchdog` itself
  still keeps a small record of every rename until the watcher stops. The
  minimum `watchdog` version is 5.0.0.
- **`repository sync` from a source checkout.** It no longer fails with
  `Permission denied: '/workspaces'`. The tracked `.env.native` no longer sets
  another machine's paths.
- **SIGTERM during a wait for the index lock.** The STDIO server now exits
  promptly with status 0 on SIGTERM while it waits for another process to finish
  writing the index. Before, the wait went on after the signal, and if it lasted
  longer than 3 seconds the server was ended with status 1.
- **Semantic builds say which limit stopped them**
  (Consiliency/Code-Index-MCP#121). When a sync from the command line reaches
  its summary-pass, summary-call or stage time limit, the warning names the
  setting that raises it. `repository summarize` does the same when a summary
  call times out. When vector writes overrun the stage limit, the reason is
  logged before the process can exit. The new `SEMANTIC_STAGE_TIMEOUT_SECONDS`
  raises the stage limit without changing health checks. The bundled `oss_high`
  profile allows 180 seconds per summary call instead of 30. Prefilled summaries
  now survive a full text-only rebuild when no profile file is installed.
- **The watcher retries after a temporary failure**
  (Consiliency/Code-Index-MCP#145) instead of dropping the change. A sync that
  fails, a repository that cannot be read for a moment, or a change made while a
  build is being published now leads to a retry, also in `repository watch`. A
  commit that changes no indexed file is retried too. An index whose build
  failed is rebuilt by these retries at most once per new commit, per server,
  apart from a rare race with another build.
- **A search or symbol lookup overtaken by a new commit or a finished build is
  run once more** (Consiliency/Code-Index-MCP#145) and answered from the new
  index, or refused with the current state, unless a reranking model was asked.
  Over HTTP the refusal now names the state in `readiness`. If the index file
  is replaced while a query opens it, `/search` and `/symbol` answer `503`, not
  `500`.
- **Changes to `.jsx` files are picked up** by incremental syncs and the watcher.
- **A file replaced by a symbolic link or a submodule leaves the index** at the
  next sync (Consiliency/Code-Index-MCP#144).
- **A commit that arrives while a sync starts is no longer marked as indexed with
  the old content** (Consiliency/Code-Index-MCP#145), for example during `git
  pull`. The sync compares again.
- **The watcher sweep no longer rebuilds the whole index for a few changed files**
  of an already indexed commit (Consiliency/Code-Index-MCP#145), unless updating
  only those files fails. Every full rebuild logs its reason.
- **`mcp-index history ingest` writes into the index that is searched** if the
  checkout is registered. It used to write to `.mcp-index/current.db` always.
- **Failing builds are retried less often** (Consiliency/Code-Index-MCP#145).
  The branch check in servers retries a build that keeps failing after 1 minute,
  then at growing intervals of up to 30 minutes, instead of on every 30-second
  poll. A new commit is still built on the next poll.
- **The periodic sweep checks every repository** even if one fails, and starts
  no repair once the watcher has been told to stop. `repository watch` also
  stops without waiting for another process that is writing the index.
- **`repository init-hooks` keeps your Git hooks.** `mcp-index repository
  init-hooks` no longer overwrites or deletes hooks it did not install. It
  renames them to `<hook>.backup.<timestamp>`, and `--disable` restores the
  newest one. A backed-up hook does not run while ours is installed. The command
  now works in linked worktrees and with a `core.hooksPath` inside the worktree.
  It refuses a hooks folder outside the worktree and its Git folder, because
  other repositories may use it.
- **`repository status` leaves the index alone.** `mcp-index repository status`
  no longer creates, initializes or migrates an index, so running it first no
  longer makes `artifact fetch-workspace` refuse a repository without one.
  `artifact reconcile-workspace` records `ready` only for an index that is
  ready.
- **Old index generations are removed as configured.** Generations beyond
  `MCP_INDEX_GENERATION_RETENTION` stayed on disk when a closed read-only
  connection had left SQLite `-wal` and `-shm` files behind. Such leftover files
  no longer protect a generation; a connection that is still reading it does.
  The first publish or failed rebuild after upgrading may remove several
  recorded generations at once, with their local semantic directories. To keep
  one, create an empty `generations/<id>.keep` file before upgrading.
- **`BenchmarkSuite` finishes when semantic search is off.** It no longer stops
  at the semantic search step. The text reports show that step as `NOT RUN`.
- **Text search keeps working when only semantic indexing fails**
  (Consiliency/Code-Index-MCP#121). If summaries, embeddings or vector writes
  fail, the update now publishes its text, and semantic search reports that it
  is not ready and why. The next commit, or `mcp-index repository sync` for that
  repository (not `--all`), continues with the missing semantic work. A running
  server or `repository watch` also retries it without a new commit, up to five
  times per commit for each running server: after 5 and 15 minutes, then after
  1, 4 and 12 hours. A restart starts the count again. They do not run if the
  summary budget (`SEMANTIC_SUMMARY_PASS_BUDGET`) was used up. These retries use
  the configured models. A first index without a model provider now gives
  working text search. `repository sync` and `artifact sync` exit 0 with a
  warning in this case; they failed before. With `SEMANTIC_STRICT_MODE=true`
  they still exit 1, although the text is published. A whole-repository
  `reindex` succeeds too and reports the gap. If semantic work fails in an
  update of a single file or folder, the previous index stays in service. A
  shutdown that stops a build keeps the previous index too, but after a new
  commit searches are refused until that commit is indexed. Files that have
  vectors are normally not embedded again. The whole repository is embedded
  again if some stored vectors are lost, if the update could not reach the
  embedding provider or the vector store at its start, or if its process was
  killed during the semantic work of a new commit. That also happens if the
  whole vector collection is gone, or if the embedding model or its settings
  changed and a new commit was indexed since. Without a new commit, run
  `mcp-index repository sync --force-full` after such a change. An index with
  missing vectors cannot be uploaded as an artifact while semantic search is
  enabled; with semantic search off, it is shared as text only.
- **`mcp-index index` commands no longer destroy a working index.** `index
  rebuild` used to move `code_index.db` to `code_index.db.<timestamp>.bak` and
  then always fail. It now changes nothing, exits 1 and points to `mcp-index
  repository sync --force-full`, as does `mcp-index preflight`. `index restore`
  replaces the current index only after a copy of the backup has passed its
  checks, and it accepts a read-only backup.
  It exits 1 and keeps the current index if the backup is missing,
  damaged or the same file as the current index, if the current index is
  read-only, or if it finds that another process has the database open. Stop any
  server first; an idle one is not always detected. `index backup` now includes
  changes still held in SQLite's journal files and replaces an earlier backup
  only with a checked copy. It exits 1 if there is no index, if the index is
  damaged, if the index changes while it is copied, or if the backup folder
  still holds SQLite journal files from an earlier one. It needs room for a
  temporary local copy of the index, and it does not overwrite a read-only
  earlier backup. Copies keep the permissions of the original files, plus write
  access for the owner. `index status` reports a missing `QDRANT_API_KEY`
  instead of ending in a traceback.
- **README, the user guides and CLI hints** are corrected against the commands,
  options, settings and paths in the product. The quick start registers and
  syncs a repository. Docker templates use the published image, and the Docker
  instructions for Linux and macOS run the installer from a downloaded file. The
  security contact is updated. The README privacy section now says what semantic
  search, a remote Qdrant and `artifact push` send. `mcp-index artifact cleanup`
  now says that it deletes nothing and shows the pruning command with
  `--dry-run`.
- **`"enabled": false` in `.mcp-index.json` stops indexing.** `repository sync`,
  `reindex`, `history ingest` and artifact restores into a registered repository
  refuse and name the file. The watcher, `sync --all` and the workspace commands
  skip the repository, and `repository status` and `list` show the setting. An
  existing index is kept and is searchable while its readiness is `ready`. After
  you enable a repository that was indexed before, a running watcher indexes the
  commits made in the meantime, also when the last build had failed. It checks
  every 30 seconds and needs tracked files without uncommitted edits, so commit
  the setting too if Git tracks that file.
- **The Git hooks respect settings that are `false`** (they need `jq`):
  `enabled`, `auto_upload`, `auto_download` and `auto_sync_on_commit`.
  `post-commit` reports success only if the sync worked. Run `mcp-index
  repository init-hooks` again to update installed hooks.
- **Unregistering a repository no longer stops the server.** Unregistering one,
  or turning off its automatic sync, could end the whole server with status 1
  while that repository's sync was running or waiting for the index lock. Now
  only that repository's watch ends, and a sync that is already running may
  finish.
- **Sharing an index between clones.** `mcp-index artifact pull`, `recover` and
  `sync` with `--repository`, and `fetch-workspace`, now accept an archive that
  another clone of the same GitHub repository published, on any machine or path.
  Before, only the clone that published it could use it. The archive must be for
  the tracked branch and the commit you have checked out. One with embeddings
  also needs semantic search with the same embedding profile settings, including
  the model server addresses. Both clones need this version: archives now name
  their repository as `owner/name`, so publish older ones again to share them.
  An archive that names another repository is refused, and archives from
  workflow runs of forks are never selected automatically. After a repository is
  renamed, update `origin` and publish again.
- **Restoring an archive after `git pull`.** These commands now use the commit
  that is checked out, not the one of the last sync. On another branch they stop
  before downloading. If a restore fails, or its process is killed, the previous
  index is left as it was.
- **The workflow from `mcp-index-kit/install.sh` builds an index again.** It called
  the disabled `mcp-index index rebuild`. It now registers and syncs the
  checkout, pull requests included, and uploads a text-only archive with its
  metadata. The installer keeps an existing file: to update, delete
  `.github/workflows/mcp-index.yml` and run it again.
  - The archives are now called `text-index-<commit>` and
    `text-index-pr-<number>`. They are unsigned, so `artifact pull --latest` and
    `artifact recover` pass over them and still find a signed release.
  - The workflow's token can now only read the repository, except in the cleanup
    job, which deletes old archives.
- **`repository status` reports an unusable `.mcp-index.json`.** It says why the
  file is ignored, with line and column for invalid JSON, and that indexing
  stays on.
- **`POST /reindex` with a path explains a semantic failure.** When only semantic
  work failed it returns `409` with the stage and a redacted reason, and says
  that the previous index stays in service. Before, it returned a plain `500`.
  A vector store that cannot be opened counts as a semantic failure too, also in
  the MCP `reindex` tool. It used to take an index without vectors out of service.
- **Semantic preflight needs no key for your own model server.** It now makes
  the same request as the indexer and the summary writer, which already worked
  without one. Hosted endpoints still need a real key. With semantic search on,
  which is the default, the gateway at startup and `mcp-index repository status`
  therefore contact these servers even if no key is set. A server that cannot be
  reached delays this by about 10 seconds with default settings, and one that
  accepts the connection but does not answer by up to about 30, or longer if its
  name has several addresses. After a failed connection the same server is not
  asked again, and the gateway repeats only the Qdrant checks after it starts
  Qdrant. An answer that is not a valid model response is reported and does not
  stop the gateway from starting. If you have no such server, set
  `SEMANTIC_SEARCH_ENABLED=false`.
- **Semantic preflight reports an unusable key for an OpenAI-compatible summary or
  embedding endpoint without showing it**, for example one that ends in a line
  break. It names the setting and sends nothing to that endpoint.
- **One unfinished Markdown file no longer takes a repository out of search.**
  An unclosed code block, an empty heading or an empty list item made the index
  build fail. A code block now closes only at a matching fence: a longer fence
  around a shorter one, or a block starting with `---`, hid the headings after
  it. The full rebuild that treesitter-chunker 8 requires (see Changed) also
  repairs an existing index.
- **Plain text with several decimal numbers or ellipses is no longer garbled**
  when it is split into sentences, and a URL that touches an email address is
  kept.
- **`scripts/cli/mcp_server_wrapper.py` starts again.** It crashed on Linux
  before the first reply, and a second SIGTERM could kill it while it was
  exiting.
- **`mcp-index preflight` gives advice that works.** It asks you to commit or
  discard tracked edits before a rebuild that they would block, reports a
  damaged index that is not registered, and looks for an index in every folder
  that the gateway searches.
- **`mcp-index preflight` finds the index that `repository sync` built.** It no
  longer says that index files are missing right after a successful sync. It
  also finishes when a restored archive names a commit that is not in this
  checkout.
- **`reindex` on a read-only server leaves the index usable.** With
  `MCP_USE_SIMPLE_DISPATCHER=true` the tool now answers with the code
  `reindex_unsupported` and changes nothing. `reindex` of the Python client
  changes nothing either, and its message says why. To update the index, run
  `mcp-index repository sync`.
- **Semantic preflight reports a blank key as missing**, and reports a Qdrant
  server whose answer it cannot use instead of failing.
- **Preflight reports, gateway status and refusals show model and Qdrant server
  addresses in one consistent form.** Existing indexes stay valid.
- **Error messages show header lines in one consistent form.** The rest of such a
  line is left out.
- **Shutdown no longer waits for a whole build.** The ref poller and
  `FileWatcher` stop waiting for another process's writer lock when they are
  stopped, and the gateway asks its own running build to stop first.
- **`FileWatcher` follows the ignore rules for ordinary events** when it is used
  without a managed index.
- **A killed build no longer marks a ready index as failed**, also with semantic
  search turned off. The next build indexes only what changed. If the process
  ended during the semantic work of a new commit, the next automatic build
  publishes the text first, also for a first index, and also if a build in
  between fails or is stopped. If that commit was already indexed, the vectors
  stay: the next commit embeds only new and missing files. Only an automatic
  full build, for example after a force-push, an automatic repair of the same
  commit, or a plain sync that has to rebuild everything then publishes the text
  first. `mcp-index repository sync --force-full` and a `reindex` of the whole
  repository do all the work at once.
- **Semantic problems say what to do.** If the semantic settings cannot be read,
  the text index is still published and the result names the setting to check. A
  changed embedding model, a missing vector collection and a missing
  `QDRANT_API_KEY` have their own messages in `repository sync`, `POST /reindex`
  and the `reindex` tool. When the embedding server does not fit the semantic
  profile, every command gives the same advice. Files that the embedding
  provider rejects no longer hold up the others, up to a fixed number of
  failures.
- **`QDRANT_URL` may be written with capitals or surrounding spaces.** Such an
  address was taken for a folder name.
- **`GET /search/term/{term}/stats` reads the index that `/search` would use**
  and answers `503` when there is none. It read the startup index before. For a
  registered repository the answer has only the `fts5` part.
- **`mcp-index history ingest` works while the vector store is down** if the
  index has no vectors. Otherwise it says why nothing was imported.
- **Restoring an archive tries the next one.** When an archive of the requested
  commit or branch cannot be used, `artifact pull`, `recover`, `sync` and
  `fetch-workspace` say why and try up to nine more. No check is relaxed. The
  gateway's startup log names the archive it installed.
- **The index kit's download script works again.**
  `mcp-index-kit/templates/download-index.sh` uses `mcp-index artifact pull`, which
  installs signed archives only. The unused `github-workflow.yml` template is gone;
  `mcp-index-kit/install.sh` writes the workflow.
- **The index kit's `push` command says that it uploads nothing.** It exits 1 and
  points to the workflow, which builds and uploads an archive for a push to the
  default branch or a pull request.
- **Symbols in JavaScript, TypeScript, C++, HTML and CSS files with non-ASCII
  characters are right.** After the first such character, or in a file with a
  byte order mark, names and signatures came from the wrong place. CSS names
  with characters outside Latin, such as Chinese or Cyrillic ones, are still cut
  short or missing. The full rebuild that treesitter-chunker 8 requires (see
  Changed) also repairs an existing index.
- **A failed build no longer marks a ready index as unproven.** When a sync,
  update or automatic rebuild fails, for example because a plugin times out or
  cannot parse more than five files, search keeps working if the previous index
  matches the current commit. The failure stays visible until a build succeeds.
  An index file that was replaced from outside before or during such a build is
  refused, also while the build runs. A ready index is no longer refused for a
  moment while a build is being stopped.
- **A failed or cancelled `reindex` no longer takes a good index out of
  service** (Consiliency/Code-Index-MCP#208). It now works like a failed
  `mcp-index repository sync`: if the index was ready before the call and its
  file was not changed, queries keep using it while it matches the current
  commit. This holds for one path and for the whole repository, over MCP, HTTP
  and the Python client.
  - The answer is still an error. The MCP tool and the Python client's exception
    say whether the previous index stays in service. Status shows
    `partial_index_failure` until a build succeeds, and says so if the build was
    cancelled and did not fail. `last_sync_error` names the file and the cause.
  - An index that was not ready before does not become ready, and one whose file
    was replaced or damaged is still refused. So is any index after a failure if
    the build could not write its record, for example into a write-protected
    `.mcp-index` folder.
  - After a failed `reindex` of an outdated index, search may answer from that
    previous index while a new build runs. Such an answer is labelled
    `stale_commit`, as after a failed sync. Before, it was refused. Without a
    running build, an outdated index is still refused.
- **`last_sync_error` names a replaced index file**, also when the build during
  which it was replaced failed or was stopped. Before, it named only the stop.
- **`stale_commit` advises `mcp-index repository sync` first.** It is cheaper
  than a `reindex` of the whole repository. For edited tracked files the advice
  is to commit or discard them before a sync, now also in `rollout_remediation`,
  behind `HEAD` and after a failed build.
- **`mcp-index preflight` mentions a failed or cancelled build that kept the
  index.** Before, it said that all is well. For an index behind `HEAD` it now
  advises an ordinary `mcp-index repository sync`, not `--force-full`.
- **Status shows a running build also when queries are refused**, for example
  after the index file was replaced or while the first index is built. The `rebuild`
  object is filled in, and the advice is to wait, not to run `reindex`.
- **Status and refusals that advise `reindex` also name the command**,
  `mcp-index repository sync`, because the command line has no `reindex`. So do
  the `hint` of `full_rebuild_required`, unless something else has to be done
  first, and that of a failed `reindex`.
- **Advice names four obstacles before it names a sync.** They are tracked edits,
  another branch, indexing that is turned off in `.mcp-index.json`, and more
  unparsed files than a build may publish. Before, some advice named only a sync
  that was then refused or failed again. This applies to registered repositories
  whose index is not ready or whose last build failed, in `remediation`,
  `rollout_remediation`, the hint of `full_rebuild_required` and
  `mcp-index preflight`. Preflight also names them in place of `artifact sync`.
- **A file that cannot be indexed no longer costs embeddings again and again.**
  With semantic search on, every automatic retry of a commit with such a file
  embedded the whole repository and then threw the result away. A build now
  starts no further summaries or embeddings once a file has failed. The first
  successful build after such a failure embeds all files once.
- **The support matrix describes staged builds with semantic work.** It says what
  readiness reports and what queries get when only semantic work fails, when such
  a build is killed or stopped, and when a server tries again by itself. It also
  says that a `reindex` of a whole repository runs on an index that is not
  `ready`.
- **The support matrix is corrected on BAML recordings.** Without `BAML_HOME`, a
  source checkout keeps them in its own `.baml/btel`, not in your home folder. At
  `medium` and `high` they contain source code even with `http_bodies = false`.

## [1.6.0] - 2026-11-09

Prepared minor release: the port to the `mcp` 2.x SDK (Code-Index-MCP#124,
with #128, #131 and #127 in #132 and its re-check fixes in #135), so
`index-it-mcp` co-installs with PMCP 3.x; the watcher sweep, incremental sync
and generation-retention fixes (Code-Index-MCP#114 and #111 in #129, follow-ups
in #130). This section does not imply publication; protected-main dispatch and
independent delivered-artifact acceptance are separate gates.

Published on 2026-11-09 (2026-11-10 UTC); delivered acceptance is partial.

### Changed

**Port to the `mcp` 2.x SDK** (Consiliency/Code-Index-MCP#124)

- The STDIO server runs on the `mcp` 2.x SDK. The requirement is now
  `mcp>=2.2,<2.4` (locked at 2.3.0), so `index-it-mcp` installs in the same
  environment as PMCP 3.x (`mcp>=2.2,<3`) and `phase-loop-runtime==0.7.30`
  with a clean `uv pip check`. `jsonschema` is now a direct dependency.
- The cap below 2.4 is deliberate. The Tasks runtime depends on the SDK's
  `Server.middleware`, which mcp marks provisional ("may change in a 2.x minor
  release"). Each new mcp minor must be re-tested before the cap is widened.
  At startup the server also checks the middleware contract it needs and fails
  with an actionable message if an installed mcp lacks it.
- Clients see the same tools, input and output schemas, results, error codes
  (except for methods the server does not serve, below) and readiness-aware
  `index_unavailable` responses. The port keeps two
  contracts the 1.x SDK's `call_tool` decorator provided and the 2.x lowlevel
  server dropped: arguments are validated against each tool's `inputSchema`
  (`Input validation error: ...` results), and a failing tool returns an
  `isError` result instead of a JSON-RPC error.
- The 2.x SDK removed its experimental Tasks runtime. A repo-owned runtime keeps
  task-augmented `reindex` and `write_summaries`, the `tasks` capability, and
  `tasks/get`, `tasks/result`, `tasks/list` and `tasks/cancel`, with the 1.x
  results and error codes, on connections negotiated at a handshake-era
  protocol revision (2025-11-25 and earlier).
- Clients that probe `server/discover` now negotiate protocol revision
  2026-07-28 instead of falling back to `initialize` at 2025-11-25. Claude
  Code 2.1.x does this. On that revision, which has no Tasks, `tools/list`
  omits `execution`, task metadata on `tools/call` is ignored (the call runs
  synchronously), `tasks/*` answer `-32601`, and results add `resultType` and
  a `serverInfo` `_meta` stamp. The official Python SDK's `ClientSession`, the
  1.x SDK client and the PMCP 3.x gateway negotiate 2025-11-25.
- Every tool's `outputSchema` now carries the top-level `"type": "object"` the
  MCP schema requires and the 2.x SDK enforces. Each schema's `oneOf` branches
  were already objects, so the same results validate.
- Requests for methods the server does not serve now answer `-32601` (Method
  not found) with the method name in `data`, per JSON-RPC; the 1.x SDK
  answered unknown methods with `-32602`.
- The PMCP pilot's client uses `streamable_http_client` with an `httpx2`
  client, because the 2.x SDK removed `streamablehttp_client`.

- Task retention is bounded. A task's `ttl` is clamped to between one minute
  and one hour, a task without one gets one hour, and the effective value is
  returned. The one-minute floor means a `tasks/result` woken by the completion
  always finds the result, even for `ttl: 0`. Expiry starts when a task
  finishes, so a running task is never purged. At most 256 tasks are kept: the
  oldest finished tasks are evicted first, but never a task that still has a
  `tasks/result` waiter or that finished within the last minute. When every
  slot holds a running, awaited or just-finished task, a new task is refused,
  and the client gets that reason ("Too many tasks (256 running or awaiting
  retrieval); retry after one finishes") rather than an opaque
  `"details": "ValueError"`. (Consiliency/Code-Index-MCP#132 re-check)
- Concurrent `tasks/result` requests for the same task are all answered when
  the task finishes. Previously, as in the 1.x SDK runtime, a second request
  left the first one waiting forever. Deleting or expiring a task now wakes its
  waiters, which get `-32602`.
- On the POSIX STDIO transport, a line that is not a valid JSON-RPC message
  gets a JSON-RPC error instead of no reply (the 2.x transport drops it
  silently): `-32700` (Parse error, `id` null) for invalid JSON, and `-32600`
  (Invalid Request) for other JSON, echoing a string or integer `id`. A
  malformed *response* (`result` or `error` with no `method`) is dropped with a
  debug log instead, because responses are never answered and its `id` belongs
  to the server's own requests. Blank lines are ignored. A warning logs only the
  size and the error code. On Windows the SDK's own STDIO reader is used, and
  malformed lines are still dropped silently.
- On protocol 2026-07-28, which has no server-to-client requests, summarization
  no longer attempts MCP sampling for every chunk. It logs once and uses the
  next summarization path.

### Fixed

**Watcher sweep and generation retention** (Consiliency/Code-Index-MCP#114)

- The watcher sweep counted files the indexer never stores (disabled-by-default
  languages such as YAML, shell and JSON, and unsupported extensions) as
  "created" drift. On this repository that was 112 files, so every sweep
  (default 60 minutes) forced a full rebuild that could not clear the drift,
  left readiness at `missing_provenance` during each rebuild, and published a
  new generation each time. The sweep, the full index walk and single-file
  indexing now share one admission predicate
  (`mcp_server/indexing/admission.py`, `EnhancedDispatcher.index_admission_reason`):
  the same extension, plugin-enablement and exclusion rules. Right after a full
  rebuild the sweep reports no drift. Rows a rebuild deliberately retains
  (imported documents and history) are no longer reported as deleted.
- Drift that survives a *successful* reconciliation is not reconciled again
  until the tracked tree or the drift itself changes; the sweep logs it once.
  A reconciliation that failed, was refused or raised is retried on the next
  sweep, then with exponential backoff capped at 16 sweeps.
- Bounded generation retention. Each publication and each failed rebuild is
  recorded in `generations/generation-history.json`, and only recorded
  generations can be pruned: after a publication, recorded generations beyond
  the live one plus the `MCP_INDEX_GENERATION_RETENTION` (default 2, minimum 1)
  most recently live previous generations, and recorded failed generations
  beyond the newest one. Never removed: generations without a record
  (everything from before the upgrade, or after a lost history file), any
  generation a registry entry references, generations pinned with a
  `generations/<id>.keep` file, and any generation a reader may still hold (its
  SQLite sidecars exist, or a process has it open). The semantic directory and
  sidecars are removed before the database, and the history file is fsynced.
  Quarantine copies and server-side Qdrant collections are not touched.
- Sandboxed plugin workers kept per-file in-memory state keyed by each
  rebuild's staging path, which grew by about 11 MB per rebuild of a 29-file
  fixture. A staged build now releases the repository's plugin workers while
  queries are still fenced; they restart on next use.

**Incremental sync of non-indexable files** (Consiliency/Code-Index-MCP#111)

- Incremental sync failed with `Staged rebuild failed (RuntimeError)` when a
  commit touched a file in a language with no enabled plugin, such as a
  workflow `.yml`. Incremental sync now asks the shared admission predicate,
  as the full walk does: files it rejects are ignored, an indexed file that is
  no longer admitted is deleted, and a rename to a non-indexable path (for
  example `notes.md` to `notes.txt`) deletes the old row. The result matches a
  full rebuild. A file the predicate admits whose plugin fails to resolve (for
  example a sandbox worker that does not start) is a failure in both the
  incremental and the full path, so the previous generation is kept.
- A failed staged rebuild's stored `last_sync_error` and the `repository sync`
  output now include the message of the rebuild's own refusal and a bounded
  summary of the per-file errors (at most five, checkout and staging paths
  removed). Text from other exceptions is still reported by type only.
- The shared secret redaction used for these errors and rerank diagnostics now
  also covers GitHub tokens (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`,
  `github_pat_`), AWS access key ids, Slack tokens, PEM private keys, URL
  credentials and `*secret*`/`*token*`/`*password*` key-value pairs.

**`serverInfo.version`** (Consiliency/Code-Index-MCP#128)

- The STDIO `initialize` reply's `serverInfo.version` is the `index-it-mcp`
  version (`mcp_server.__version__`), not the `mcp` library version. The same
  version is stamped on 2026-07-28 results.

**Grammar prefetch retries** (Consiliency/Code-Index-MCP#131)

- `mcp-index grammars prefetch` retries transient download failures from the
  language pack's GitHub release assets: HTTP 5xx and 429, connection resets
  and timeouts. It makes at most 5 attempts, with equal-jitter exponential
  backoff (4 s doubling, capped at 60 s); no retry starts that would sleep past
  a 120 s budget. Refused connections, DNS lookup failures and HTTP 408 are also
  retried. Other HTTP 4xx such as 404, checksum mismatches and unrecognized
  failures fail on the first attempt. Retries and the final error name only the URL (without credentials,
  query or fragment) and the status. CI, Release Automation and the production
  Dockerfile all prefetch through this command.

**PMCP pilot grammar cache** (Consiliency/Code-Index-MCP#127)

- `scripts/v13_pmcp_pilot.py` now gives its fixtures and network-denied sandbox
  workers a prefetched grammar cache. `prepare` prefetches into an explicit
  cache, then binds it in the manifest: `--grammar-cache`, else the caller's
  `TREE_SITTER_LANGUAGE_PACK_CACHE_DIR`, else `<root>/grammar-cache`. Every
  mode checks the cache offline before it starts. The fixture, server,
  registration and lifecycle environments get
  `TREE_SITTER_LANGUAGE_PACK_CACHE_DIR`, plus a manifest URL that refuses
  downloads, so offline mode's `reindex` no longer fails with
  `grammar_unavailable`.

### Upgrade notes
- **`mcp` 2.x is required.** This release requires `mcp>=2.2,<2.4` (locked at
  2.3.0). Drop any `mcp<2` pin installed alongside `index-it-mcp` (the
  workaround for `1.4.1` and `1.5.0`, and what `1.5.1` itself requires): it
  makes the install unresolvable. Code that imports the `mcp` SDK in the same
  environment must use the 2.x API.
- **Co-install with PMCP 3.x.** `index-it-mcp` now installs in the same
  environment as PMCP 3.x (`mcp>=2.2,<3`) and `phase-loop-runtime==0.7.30`
  with a clean `uv pip check`. `1.5.1` could not share an environment with
  PMCP 3.x.
- **Claude Code negotiates protocol 2026-07-28.** Claude Code 2.1.x probes
  `server/discover` and negotiates 2026-07-28, which has no Tasks: task metadata
  on `tools/call` is ignored, the call runs synchronously and `tasks/*` answer
  `-32601`. The tools, their schemas and their results do not change.
  Task-augmented `reindex` and `write_summaries` remain available to clients
  that negotiate 2025-11-25 or earlier (the official Python SDK `ClientSession`,
  the 1.x SDK client and the PMCP 3.x gateway). The official Python SDK 2.x has
  no Tasks client; its `ClientSession` validates every `tools/call` result as a
  `CallToolResult`, so task clients must speak the 2025-11-25 wire directly.
- **The `mcp` cap moves one minor at a time.** The cap below 2.4 is deliberate:
  the Tasks runtime depends on the SDK's provisional `Server.middleware`. Each
  new `mcp` minor will be re-tested before the cap is widened to it.
- **Generation retention is automatic.** After each publication only the live
  generation, the `MCP_INDEX_GENERATION_RETENTION` (default 2) most recent
  previous ones and the newest failed one are kept. Generations that exist
  before the upgrade are never pruned automatically; remove them by hand once
  they are no longer needed. Only generations published or failed after the
  upgrade count towards retention.
- After deploying, hosts that worked around Consiliency/Code-Index-MCP#114 with
  a long `MCP_WATCHER_SWEEP_MINUTES` (for example 1440) can return to the
  default.
- PMCP pilot manifests prepared before this change lack `grammar_cache`. Run
  `prepare` again.

### Known follow-ups
- Consiliency/Code-Index-MCP#133: move the PMCP pilot from pmcp 2.7.3 to 3.x and
  re-run offline and rehearsal acceptance.
- Consiliency/Code-Index-MCP#134: delete the unported legacy scripts
  (`patch_mcp_server.py`, `scripts/cli` servers).
- Consiliency/Code-Index-MCP#121: plan a first semantic build and retire legacy
  Qdrant collections.
- Consiliency/Code-Index-MCP#117: per-language degradation when a tree-sitter
  grammar is unavailable.

## [1.5.1] - 2026-11-08

Prepared corrective release for published `1.5.0` and `1.4.1`: cap `mcp` below
2 so a plain install, with no separate `mcp` constraint, can start STDIO.
This section does not imply publication; protected-main dispatch and
independent delivered-artifact acceptance are separate gates.

Published on 2026-11-08 (2026-11-09 UTC).

### Fixed
- **Plain installs could not start STDIO.** `1.5.0` and `1.4.1` declare
  `mcp>=1.0.0` with no upper bound, so `pip install index-it-mcp==1.5.0`
  resolves `mcp` 2.x, and `index-it-mcp stdio` fails at import with
  `ImportError: cannot import name 'McpError' from 'mcp.shared.exceptions'`.
  Release smoke and the PMCP pilot install under `uv.lock` (`mcp` 1.27.0), so
  neither caught it. The requirement is now `mcp>=1.27,<2`; the locked version
  stays 1.27.0.

### Added
- `scripts/release_smoke.py --unconstrained`, run by `make release-smoke` and
  so by the CI agent gate and Release Automation. It installs the built (or
  delivered) wheel into a fresh Python 3.12 venv with no lock constraints, so
  the newest versions the wheel allows resolve. It then checks
  `index-it-mcp --version`, prefetches grammars into an explicit
  `TREE_SITTER_LANGUAGE_PACK_CACHE_DIR`, and runs an MCP initialize and
  tools/list exchange over raw JSON-RPC, then the lexical STDIO queries. It
  fails on `1.5.0`'s requirements (`mcp` 2.3.0) and passes with the cap
  (`mcp` 1.30.0).

### Upgrade notes
- **Do not install `1.5.0` or `1.4.1` without constraining `mcp` below 2**,
  even as `index-it-mcp==1.5.0`. Install `1.5.1`. Hosts that
  must stay on `1.4.1` (for example glibc older than 2.34) add `"mcp<2"` to the
  same install command. After `1.5.1` is published and accepted, the owner plans
  to yank `1.5.0` and `1.4.1`.
- **No co-install with `mcp` 2.x.** Environments that need `mcp` 2.x, such as
  PMCP 3.x, cannot install `1.5.1` in the same environment. Run it in its own
  environment until the port lands.
- No index, schema or configuration changes from `1.5.0`; its upgrade notes
  still apply when upgrading from `1.4.x`.

### Known follow-ups
- Consiliency/Code-Index-MCP#124: port the STDIO server to `mcp` 2.x and lift
  the cap.

## [1.5.0] - 2026-11-08

Prepared minor release for Code-Index-MCP#115 and Code-Index-MCP#119: the
treesitter-chunker 6 / tree-sitter 0.26 parser-stack upgrade and the
baml-bridge 0.23.0 alignment, so `index-it-mcp` can share one environment with
`phase-loop-runtime` 0.7.30. This section does not imply publication;
protected-main dispatch and independent delivered-artifact acceptance are
separate gates.

Published on 2026-11-08 (2026-11-09 UTC), later yanked on PyPI.

### Changed
- `baml-bridge` and the BAML toolchain move from 0.20.1 to 0.23.0, matching
  `phase-loop-runtime` 0.7.29+ so both can share one environment. `baml_sdk/` is
  regenerated (Consiliency/Code-Index-MCP#119).
- baml-bridge 0.21+ records every BAML call under `~/.baml/btel` and uploads the
  recordings to Boundary's cloud when `BOUNDARY_API_KEY` or a saved Boundary
  login exists. Recording and upload stay **off by default**: the generated SDK
  bakes `off`, so unset, blank and whitespace values of the new
  `MCP_BAML_TELEMETRY` variable mean off, whatever imports `baml_sdk` first.
  `MCP_BAML_TELEMETRY=low|medium|high` opts in. That uploads prompts containing
  source code whenever a Boundary key or login is present. Upstream's
  `BAML_TELEMETRY` is ignored. See `docs/SUPPORT_MATRIX.md`.
- LLM calls now time out after 5 minutes in total, or 10 seconds to connect; they
  had no limit before. On the single-file summarization path, a stalled provider
  can take up to 5 minutes for the batch call and up to 5 minutes for each chunk
  in the fallback.
- Generated `FunctionSpec.client_id()` is now `requested_model()`, returning the
  bare model name.
- `scripts/generate_baml_sdk.py` clears `baml_sdk/` before generating, so modules
  a newer toolchain dropped don't survive. It and CI set `DO_NOT_TRACK=1`, which
  stops `baml-cli` usage pings.
- Parser stack moves to treesitter-chunker 6.x, tree-sitter 0.26.x and
  tree-sitter-language-pack 1.20.x, matching the other Consiliency repositories
  (Consiliency/Code-Index-MCP#115).
- The required agent gate runs on Python 3.12, 3.13 and 3.14.

### Added
- `mcp-index grammars prefetch` and `mcp-index grammars check` manage the
  language-pack grammar cache. Language-pack 1.20 downloads grammars on first
  use, so CI, container images and the devcontainer prefetch them.
  `--export-libs DIR` writes a shared library directory for
  `TREE_SITTER_LANGUAGE_PACK_LIBS_DIR`, which images use because the pack only
  accepts a per-user cache. See `docs/SUPPORT_MATRIX.md` for the cache location
  and offline use.
- `get_status` reports a `grammars` block (`ready` or `grammar_unavailable`,
  with the missing grammars and affected languages), and the server logs an
  error at startup when registry grammars cannot load offline.

### Fixed
- Pack grammar lookups use `csharp` for the `c_sharp` language; the public
  language code is unchanged.
- Sandboxed plugin workers keep the host grammar cache root and libs
  directory after their environment is scrubbed, instead of starting from a
  cold cache.
- Sandboxed plugin workers warm the chunker parser for their language before
  installing the filesystem guard. Chunker 6 reads installed package metadata
  on the first python/javascript parser load, and the guard made `chunk_text`
  fail, so the sandboxed Python plugin stored no chunks.
- Network-denied sandbox workers never download grammars. The pack downloads
  from native code the Python socket guard cannot see, so a cold or
  rolled-over cache made workers fetch from GitHub and write into the host
  cache. Workers now load only already-extracted grammars and fail the plugin
  load closed otherwise.
- A file whose grammar cannot load offline fails indexing with
  `grammar_unavailable` instead of being stored without chunks, so a reindex no
  longer publishes a silently degraded generation.
- Shutdown asks an in-flight staged rebuild to stop before it publishes, so the
  shutdown watchdog no longer force-exits (exit code 1) a service whose
  rebuild was still running when the signal arrived.
- `grammars prefetch --export-libs` replaces each library atomically, refuses
  symlinked or other-writable targets and directories that hold other files,
  and never changes the mode of an existing directory. `grammars check` fails
  on an unsafe `TREE_SITTER_LANGUAGE_PACK_LIBS_DIR`.
- The release smoke harness passes the grammar location through and keeps the
  private grammar cache out of its world-writable cleanup sweep.
- The devcontainer moves to Debian bookworm because the language-pack wheels
  need glibc 2.34 or newer.

### Upgrade notes
- **Full rebuild required.** Chunk ids move to the `treesitter_chunk_id_v6`
  scheme. Indexes built with chunker 4.x report `scheme_mismatch` and fail
  closed until a full `reindex`; they are never mixed with 6.x ids. Semantic
  profiles fingerprint the chunker version, so existing vectors read as
  profile-incompatible until they are rebuilt or re-embedded.
- 6.0 drops erroneous keyword-only `lambda` fragment chunks from Python and
  changes CRLF handling in `chunk_file`. LF chunk ids are otherwise unchanged.
- **Grammar prefetch is mandatory.** Run `mcp-index grammars prefetch` after
  installing, and again after every language-pack upgrade, while network
  access is available. Sandboxed workers do not download a missing grammar:
  without a prefetch every file whose plugin needs a grammar fails with
  `grammar_unavailable`, and a reindex does not publish its generation.
- `mcp-index grammars check` now fails when `TREE_SITTER_LANGUAGE_PACK_LIBS_DIR`
  is unsafe (a symlink, not owned by root or the running user, or group- or
  other-writable); `get_status` reports that case as `libs_dir_unsafe`.
- **Semantic vectors need re-embedding.** After the full reindex, rebuild the
  semantic profile's summaries and vectors; 4.x vectors are never reused for
  6.x chunk ids. Budget the inference run before rebuilding large corpora.
- **glibc 2.34 or newer.** tree-sitter-language-pack 1.20 Linux wheels require
  glibc 2.34+ (for example Debian 12, Ubuntu 22.04, RHEL 9). Hosts on older
  glibc cannot install this release; stay on `1.4.1` there.
- **Dependency floor.** `tree-sitter>=0.26,<0.27`, `treesitter-chunker>=6,<7`
  and `tree-sitter-language-pack>=1.20,<1.21`. This lets `index-it-mcp` share
  an environment with other tools that pin tree-sitter 0.26.

- **baml-bridge 0.23.0.** `baml-bridge==0.23.0` replaces 0.20.1. Environments
  that pin `baml-bridge==0.20.1` cannot install this release; tools that pin
  0.23.0, such as `phase-loop-runtime` 0.7.30, now co-install. Code that imports
  the checked-in `baml_sdk/` gets the regenerated 0.23.0 SDK.
- **BAML call recording and upload are off by default.** Leave
  `MCP_BAML_TELEMETRY` unset (or `off`) to keep it that way. Setting
  `MCP_BAML_TELEMETRY=low|medium|high` records calls under `~/.baml` and, when
  `BOUNDARY_API_KEY` or a saved Boundary login exists, **uploads prompts that
  contain your source code** to Boundary. The level is read at the first
  `import baml_sdk`, so restart the service after changing it.
- **Upstream `BAML_TELEMETRY` is ignored.** Only `MCP_BAML_TELEMETRY` controls
  recording; existing `BAML_TELEMETRY` settings have no effect.
- **New LLM timeouts.** Summarization calls now stop after 5 minutes in total or
  10 seconds to connect. Size batch jobs for a worst case of 5 minutes for the
  batch call plus 5 minutes per chunk on the single-file fallback path.
- **`client_id()` renamed to `requested_model()`.** Callers of the generated
  `FunctionSpec.client_id()` must switch to `requested_model()`, which returns
  the bare model name.

### Known follow-ups
- Consiliency/Code-Index-MCP#117: a missing grammar currently blocks the whole
  repository's generation in every language. Per-language degradation is
  planned; until then, prefetch on every host.

## [1.4.1] - 2026-10-12

Prepared corrective release for Code-Index-MCP#97. This section does not imply publication;
protected-main dispatch and independent delivered-artifact acceptance are separate gates.

Published on 2026-10-12 (2026-10-13 UTC), later yanked on PyPI.

### Fixed
- Installed wheel and non-root container startup, SQLite upgrade and MCP lifecycle checks.
- Repository state, query refusal and generation fencing across interrupted indexing.
- Path, credential, artifact and local-inference policy boundaries.
- SQLite/vector reconciliation, staged corpus provenance and duplicate vector mapping counts.
- Disabled watcher admission, bounded shutdown and repository selectors in the admin UI.
- Signed artifact metadata binds repository identity and archive checksum; restores use fresh output directories.
- Staged reindex cancellation and durable row counts, independent ignore rules, cleanup failures and multi-language search scope.

### Verified
- Original pre-review pilot: installed PMCP 2.7.3, Inspector 2.6.0 and admin workflows on Linux/Python 3.12.
- Original bounded synthetic local-inference pilot with durable accounting and query/index contention; runtime repairs require fresh candidate-bound acceptance.
- Version-specific release checks and final review are tracked in `docs/operations/v13-release.md`.

### Limits
- Controlled rollout only; multi-repo and STDIO remain beta. No automatic fleet indexing.
- Other operating systems, Python 3.13+, broad retrieval quality and default reranking
  require separate evidence. Provider immutable revisions were unreported in the pilot.
- Archive-only signatures from earlier versions are rejected in enforce mode; prepare and sign canonical metadata as documented in `docs/security/attestation.md`.

## [1.4.0] — 2026-07-19

Minor feature release that lands the provider-neutral inference stack, the
tree-sitter chunker v4, and safer index rebuild/rollout gating on top of the
`1.3.1` hardening surface.

### Added
- Provider-neutral inference boundary so semantic/inference backends can be
  swapped behind a stable interface without changing caller contracts (#74).
- Tree-sitter chunker v4 adoption for more accurate and stable code chunking
  across supported languages (#79).
- Collection-resident, provenance-bound inference rollout gate (INFERLIVEGATE)
  that only activates inference for verified, provenance-tracked collections
  (#83).
- Roadmap v12 charting the next feature and hardening milestones (#77) and an
  inference-rollout operations runbook (#86).

### Changed
- Chunk-identity hardening via the CHUNKERSAFE guard, atomic index rebuild, and
  crash-ledger drain so interrupted rebuilds recover without corrupt or
  duplicated chunks (#84).
- Inference hygiene tightened end to end (INFERPOLISH) (#82).
- Four Lane A cleanups, including an explicit INDEX_LOCKED readiness state for
  concurrent index operations (#85).
- CI now derives the GHCR image namespace from the repository owner so release
  images publish correctly after the organization transfer (#89).
- Author standardization and CODEOWNERS added for deterministic review routing
  (#87, #88).

### Fixed
- Release container images are signed without crane, and the ownerless install
  URLs in the release automation and install scripts were corrected (#92).

## [1.3.1] — 2026-07-10

### Fixed
- Enforced the FastAPI JWT boundary independently from the optional local
  STDIO handshake and removed ambiguous repository-selector fallback.
- Made staged index recovery atomic and fail closed, unified summarization
  results, and bounded sandbox worker lifecycle and request handling.
- Restored deterministic local quality gates, release-critical typing, and
  hermetic test execution across the supported release matrix.
- Split release preparation from protected-main publication and pinned every
  external GitHub Action to an immutable upstream commit.

### Release status
- Package, runtime, active documentation, installers, and local build artifacts
  are prepared as `1.3.1` / `v1.3.1`.
- No tag, GitHub release, container image, attestation, or PyPI package was
  published by this hardening phase.

Published later the same day, 2026-07-10; later yanked on PyPI.

## [1.3.0] — 2026-07-06

### Added
- Added the public `mcp_server.client` Python API with typed local search,
  symbol lookup, reindex, and status operations for programmatic use without
  starting MCP STDIO or FastAPI.
- Added source metadata filters for ordinary code, friction signals, and
  historical GitHub issue context across the direct client, MCP tool handlers,
  and FastAPI `/search`.

### Changed
- Advanced the repo-owned package, runtime, release automation, installer, and
  active public documentation surface from `1.2.0` / `v1.2.0` to `1.3.0` /
  `v1.3.0`.
- Preserved `index-it-mcp` as the canonical Python distribution while keeping
  `code-index-mcp` limited to repository, client-local server, and container
  naming surfaces.

## [1.2.0] — 2026-04-25

### Changed (GAREL — stable surface preparation)
- Prepared the stable `1.2.0` / `v1.2.0` repo-owned release surface across
  package metadata, runtime metadata, release automation defaults, active
  install docs, support docs, and Docker installer helpers.
- Preserved `v1.2.0-rc8` as historical prerelease soak evidence only while
  routing the actual stable dispatch and GA release evidence to downstream
  `GADISP`.

### Known limitations
- This phase did not dispatch the stable release; GitHub Latest and Docker
  `latest` remain stable-only outputs that are still verified in `GADISP`.
- Beta, experimental, unsupported, and disabled-by-default support-tier limits
  remain governed by `docs/SUPPORT_MATRIX.md`; stable surface prep does not
  broaden product topology or runtime claims.

## [1.2.0-rc8] — 2026-04-25

### Changed (GARECUT — post-remediation RC recut freeze)
- Advanced the active remediated RC recut contract to `1.2.0-rc8` /
  `v1.2.0-rc8` across package metadata, runtime metadata, release automation
  defaults, and installer helpers without widening into GA channel changes.
- Froze the rc8 recut evidence and final-decision handoff expectations so a
  blocked or successful prerelease proof can route the next work either back
  through renewed GAREL or into a GARECUT rerun without silently authorizing
  GA.

### Known limitations
- `v1.2.0-rc8` remains a prerelease RC/public-alpha or beta channel artifact;
- it does not authorize GA wording, GitHub Latest promotion, or stable Docker
  `latest`; GitHub Latest is not the RC policy source.
- GARECUT dispatch still requires a clean enough release worktree, `HEAD ==
  origin/main`, and unused local plus remote `v1.2.0-rc8` tags before
  `gh workflow run` may execute.

## [1.2.0-rc7] — 2026-04-24

## [1.2.0-rc6] — 2026-04-24

### Changed (GARC — follow-up RC soak freeze)
- Advanced the active follow-up RC contract to `1.2.0-rc6` / `v1.2.0-rc6`
  across package metadata, runtime metadata, release automation defaults,
  installer helpers, README status, and the active Docker/MCP configuration
  docs.
- Added explicit follow-up RC soak operator guidance and evidence reduction for
  GARC so dispatch prerequisites, workflow observation fields, and blocked-stop
  handling are frozen before any new release mutation.

### Known limitations
- `v1.2.0-rc6` remains a prerelease RC/public-alpha or beta channel artifact;
  it does not authorize GA wording, GitHub Latest promotion, or stable Docker
  `latest`; GitHub Latest is not the RC policy source.
- GARC dispatch still requires a clean worktree plus fresh upstream
  governance/E2E/operations evidence before `gh workflow run` may execute.

## [1.2.0-rc5] — 2026-04-23

### Fixed (P27-P33 — v3 multi-repo blocker closeout)
- Added fail-closed readiness handling for missing, empty, stale, building,
  wrong-branch, and unsupported-worktree indexes. Query tools now return
  `index_unavailable` with `safe_fallback: "native_search"` instead of
  dispatching against an unsafe index.
- Hardened the v3 repository model around many unrelated repositories on one
  machine, one registered worktree per git common directory, and tracked/default
  branch indexing only.
- Added the P33 production multi-repo matrix for unrelated repo isolation,
  same-repo worktree rejection, wrong-branch safety, stale/missing index
  fallback, incremental repair, rename/delete/revert, force-push recovery, and
  wrong-artifact rejection.

### Changed (P34 — public alpha recut)
- Recut the public-alpha release contract to `1.2.0-rc5` / `v1.2.0-rc5` across
  package metadata, runtime metadata, release automation, README status,
  Docker/MCP setup docs, and `docs/SUPPORT_MATRIX.md`.
- Aligned outside-developer docs, operator runbooks, and agent handoffs on the
  readiness contract: indexed MCP results are authoritative only when readiness
  is `ready`; otherwise users should use native search or follow the returned
  remediation.
- Updated `docs/operations/deployment-runbook.md` to require P27-P33 gates,
  `make alpha-production-matrix`, docs truth tests, release metadata tests, and
  clean-checkout wheel/container smoke before public-alpha promotion.

### Known limitations
- Same-repo sibling worktrees and non-default branch queries are not independent
  indexed-search contexts in v3; they return `index_unavailable` with
  `safe_fallback: "native_search"` until a future release expands the topology
  contract.
- Language/runtime support remains scoped by `docs/SUPPORT_MATRIX.md`, release
  promotion remains gated by `docs/operations/deployment-runbook.md`, and the
  public-alpha go/no-go evidence remains linked from
  `docs/validation/private-alpha-decision.md`.

## [1.2.0-rc4] — 2026-04-22

### Added (P26 — private alpha evidence and public alpha decision)
- Added the P26 private-alpha evidence contract:
  `docs/validation/private-alpha-decision.md`,
  `docs/validation/private-alpha-evidence.schema.json`, and the ignored
  `private-alpha-evidence/` raw-output boundary.
- Added `scripts/private_alpha_evidence.py` for local private fixture runs across
  `python_repo`, `typescript_js_repo`, `mixed_docs_code_repo`,
  `multi_repo_workspace`, and `large_ignored_vendor_repo` before public alpha.
- Documented public-alpha release truth: supported install paths are
  `uv sync --locked`/STDIO and `ghcr.io/viperjuice/code-index-mcp`; language
  support is scoped by `docs/SUPPORT_MATRIX.md`; beta warnings and rollback
  instructions remain in `docs/operations/deployment-runbook.md`.

## [1.2.0-rc3] — 2026-04-21

### Changed (P21 — release contract and dependency unification)
- Unified the P21 release contract across runtime metadata, package metadata,
  README status, changelog, and release automation around `1.2.0-rc3`.
- Removed active workflow and Docker dependency references to retired
  `requirements*.txt` inputs in favor of the locked `pyproject.toml`/`uv.lock`
  dependency source.
- Expanded release metadata and requirements-consolidation tests to guard the
  P21 contract surfaces consumed by P22.

### Added (P25 — blocking release gates and automation)
- Added explicit public alpha gate jobs for dependency sync, focused format/lint,
  unit plus release smoke, integration smoke, Docker build/smoke, docs truth, and
  required-gate aggregation.
- Added release automation preflight refusal before version mutation, release
  branch creation, artifact build, tag creation, GitHub release creation, PyPI
  publish, or container publish.
- Documented the operator gate checklist and private-alpha authenticated
  attestation fallback for missing `ATTESTATION_GH_TOKEN` or repository
  attestation settings.

## [1.2.0-rc2] — 2026-04-20

### Fixed (P20 — sandbox/OpenBLAS hotfix, observability bugs)
- **(P20 SL-0)** Raised `CapabilitySet.mem_mb` default from 512 to 2048
  so sandbox-default-on plugins that transitively import numpy/OpenBLAS
  no longer abort on `RLIMIT_AS`. Closes IF-0-P20-3.
- **(P20 SL-2b)** Prometheus `/metrics` endpoint now exposes
  `mcp_tool_calls_total`, `mcp_rate_limit_sleeps_total`, and
  `mcp_artifact_errors_by_class_total`. Previously a registry split
  meant the counters lived on the default REGISTRY while the exporter
  served a private one.
- **(P20 SL-2b)** `SecretRedactionResponseMiddleware` is now applied
  on subprocess uvicorn boot. Previously it was registered in a startup
  hook that ran after FastAPI sealed its middleware stack, so subprocess
  gateways never redacted `Bearer ...` tokens in HTTP responses.

### Added (P20 — validation harness, runbook, observability smoke)
- **(P20 SL-1)** New `tests/integration/multi_repo/` harness — pytest
  fixture spawns ≥2 live uvicorn gateway subprocesses sharing one
  registry; tests cover concurrency (200 entries), cross-repo delta
  resolution, and dispatcher repo_id isolation. Closes IF-0-P20-1.
- **(P20 SL-2)** New `tests/integration/obs/` smoke — docker-compose
  Prom+Loki stack proves JSON log parse rate, counter scrape, and
  secret redaction over HTTP. Skips cleanly without docker.
- **(P20 SL-3)** New `docs/operations/deployment-runbook.md` with
  measurable bake-pass criteria, bake windows, and rollback procedures
  per stage (dev/staging/canary/full-prod). Closes IF-0-P20-2.

## [1.2.0-rc1] — 2026-04-20

### Added (P18 — Enforcement, Artifact Resilience & Ops)
- **Route auth enforcement** (IF-0-P18-4): `validate_production_config()` body fills weak-JWT, CORS-wildcard, permissive rate-limit, and weak-admin-password checks. `render_validation_errors_to_stderr()` emits `[FATAL]`/`[WARN]`-prefixed listings. Gateway startup exits non-zero on any fatal validation error in production; WARN-continues in dev/test. Auth added to `/search/capabilities`, `/graph/context`, `/graph/search`. (`mcp_server/gateway.py`, `mcp_server/config/validation.py`, `tests/security/test_route_auth_coverage.py`, `tests/security/test_startup_config_validation.py`)
- **Artifact pipeline resilience**: publisher try/finally rollback via `gh release delete` on downstream failure; `artifact_download` delta-base-missing fallback to full artifact; `_respect_rate_limit` parses `Retry-After` (int-seconds or HTTP-date, capped 300s) and distinguishes 403 (`TerminalArtifactError`) from 429 (backoff + retry); attestation preflight checks `attestations:write` scope. (`mcp_server/artifacts/publisher.py`, `artifact_download.py`, `providers/github_actions.py`, `attestation.py`)
- **Retention janitor CLI** (IF-0-P18-2): `python -m mcp_server.cli retention prune --repo OWNER/REPO [--dry-run] [--older-than-days N] [--keep-latest-n N]`. Protects `index-latest` and `isLatest=true` releases. New `mcp_server/artifacts/retention.py` policy module; new `mcp_server/cli/retention_commands.py` click group.
- **JSON logging**: hand-rolled `JSONFormatter` in `mcp_server/core/logging.py`; emits `{"timestamp","level","name","message", ...extras}`. Gated on `MCP_ENVIRONMENT=production` or `MCP_LOG_FORMAT=json`.
- **Secret redaction middleware** (IF-0-P18-1): `SecretRedactionResponseMiddleware` rewrites `Bearer \S+`, `JWT_SECRET_KEY=\S+`, `GITHUB_TOKEN=\S+` to `[REDACTED]` in 4xx/5xx response bodies. Streaming bodies pass through unmodified (documented limitation). (`mcp_server/security/security_middleware.py`)
- **Prometheus counters**: `mcp_rate_limit_sleeps_total` (no labels) and `mcp_artifact_errors_by_class_total{error_class}`. Scrapeable on `/metrics`. (`mcp_server/metrics/prometheus_exporter.py`)
- **Attestation boot probe**: `probe_gh_attestation_support()` (lru_cache'd) runs `gh attestation --help`. Boot banner emits `ATTESTATION_PREREQ` WARN if the subcommand is unavailable and `MCP_ATTESTATION_MODE=enforce`. (`mcp_server/artifacts/attestation.py`, `mcp_server/cli/stdio_runner.py`)
- **stdio_runner module surface** (IF-0-P18-3): `initialize_services()` and `call_tool(name, arguments)` hoisted from `_serve()` closures to top-level async functions. Seven runtime state variables (`dispatcher`, `plugin_manager`, `sqlite_store`, `initialization_error`, `_file_watcher`, `_indexing_thread`, `_fts_rebuild_thread`) promoted to module globals. Restores the pre-P2B test surface on the post-P2B file layout. (`mcp_server/cli/stdio_runner.py`)

### Changed (P18)
- **Plugin sandbox default** (behavioural change): `MCP_PLUGIN_SANDBOX_ENABLED=1` is no longer required — sandboxing is now ON by default. Set `MCP_PLUGIN_SANDBOX_DISABLE=1` to opt out. See `docs/security/sandbox.md` for migration notes. (`mcp_server/plugins/plugin_factory.py`)

### Fixed (P18 — P17 straggler burn-down)
- Full-suite failure count closed from 19 (P17 SL-4b close) to 4. The 17 `tests/test_mcp_server_cli.py` failures and 2 `tests/test_benchmarks.py` SLO failures now pass; residual 4 are pre-existing integration tests gated on `gh` CLI `attestations:write` scope and an unrelated P16 vocabulary signature mismatch. (`mcp_server/cli/stdio_runner.py`, `mcp_server/benchmarks/benchmark_suite.py`, `mcp_server/plugins/sandboxed_plugin.py`)

### Added (P17 — Durability & Multi-Instance Safety)
- **Registry flock protocol** (IF-0-P17-1): `RepositoryRegistry.save()` acquires
  `fcntl.flock(LOCK_EX)` on a sibling `.lock` file, then performs a read-merge-write
  with an atomic `rename()`.  Two concurrent processes calling `save()` against the same
  file no longer lose each other's writes. (`mcp_server/storage/repository_registry.py`,
  `tests/test_registry_concurrency.py`)
- **Singleton reset wired**: `reset_process_singletons()` (P16 IF-0-P16-4 stub) is now
  called at the top of `initialize_stateless_services()`.  Repeat-init in the same
  Python process yields fresh managers. (`mcp_server/cli/bootstrap.py`,
  `tests/test_singleton_reset.py`)
- **Ref-poller edge-case handling** (SL-2): `RefPoller` detects detached HEAD,
  force-push, and branch-rename; each triggers `enqueue_full_rescan(repo_id)` to prevent
  incremental indexing on a rewritten history. (`mcp_server/watcher/ref_poller.py`,
  `tests/test_ref_poller_edges.py`)
- **Sweeper observability** (SL-2): `WatcherSweeper` exceptions emit `WARNING` log and
  increment `mcp_watcher_sweep_errors_total` Prometheus counter.
  (`mcp_server/watcher/sweeper.py`, `tests/test_sweeper_observability.py`)
- **MCP_MAX_FILE_SIZE_BYTES enforced** (SL-2): Dispatcher walker (`index_directory`)
  now skips files larger than `MCP_MAX_FILE_SIZE_BYTES` (default 10 MiB); oversize
  files are logged and skipped without stalling the indexer.
  (`mcp_server/dispatcher/dispatcher_enhanced.py`)
- **Checkpoint clears on clean exit** (SL-2): `IncrementalIndexer` clears the
  checkpoint file even when `errors` is non-empty on clean exit; a re-run starts fresh
  rather than resuming from a stale error state.
  (`mcp_server/indexing/incremental_indexer.py`)
- **ENOSPC → read-only store** (SL-3): `SQLiteStore` catches `OSError(ENOSPC)` on
  `commit()`, transitions to read-only mode, and increments
  `mcp_storage_readonly_total`.  The server keeps serving reads without crashing.
  (`mcp_server/storage/sqlite_store.py`, `tests/test_disk_full.py`)
- **Schema migration backup** (SL-3): `SchemaMigrator.migrate_artifact()` writes a
  timestamped `.backup` copy of the DB before any migration; rollback-on-failure
  restores from backup. (`mcp_server/storage/schema_migrator.py`,
  `tests/test_schema_migration_backup.py`)
- **UnknownSchemaVersionError in core/errors.py** (SL-3): `UnknownSchemaVersionError`
  promoted from `schema_migrator.py` to `mcp_server/core/errors.py`, extending the P16
  IF-0-P16-1 taxonomy by one class.
- **RerankerFactory.create_default()** (SL-4): `RerankerFactory.create_default()`
  returns a functional reranker; resolves the P14 carry-over.
  (`mcp_server/plugins/reranker_factory.py`)
- **Ruff F401 clean** (SL-4): `ruff F401` count across `mcp_server/dispatcher`,
  `mcp_server/storage`, `mcp_server/watcher` is 0.
- **Multi-instance runbook** (SL-docs): `docs/operations/multi-instance.md` — flock
  protocol, singleton-reset semantics, DR/recovery procedure.
- **Vocabulary freeze** (IF-0-P17-1): Registry flock + read-merge-write pattern is
  frozen as a named interface for cross-phase reference.
- **Test-debt ledger** (SL-docs): `docs/operations/known-test-debt.md` enumerates
  residual failures after P17 close (56 total; 9 cross-repo coordinator carry-over +
  47 pre-existing in other modules).

### Added (P16 — Shared Vocabulary Preamble)
- **Frozen error taxonomy** (IF-0-P16-1): New error classes `TransientArtifactError`, `TerminalArtifactError`, and `SchemaMigrationError` in `mcp_server/core/errors.py` for structured error handling in artifact operations. Stubs only — no consumer wiring.
- **Lazy env-var getters** (IF-0-P16-2): Five new environment variable getters in `mcp_server/config/env_vars.py` — `get_max_file_size_bytes()`, `get_artifact_retention_count()`, `get_artifact_retention_days()`, `get_disk_readonly_threshold_mb()`, and `get_publish_rollback_enabled()` — with sensible defaults. Stubs only — no consumer wiring.
- **ValidationError dataclass + validate_production_config** (IF-0-P16-3): New `ValidationError` dataclass and keyword-only `validate_production_config(environment: str = "production")` function in `mcp_server/config/validation.py`. Stubs only — no consumer wiring.
- **reset_process_singletons** (IF-0-P16-4): New utility function in `mcp_server/cli/bootstrap.py` for test isolation and graceful restarts. Stubs only — no consumer wiring.

### Added (P15 — Security Hardening)
- **Plugin sandboxing** (IF-0-P15-1): Plugins execute in isolated worker processes with JSON-line IPC, 30s timeout, and capability-based restrictions. New `mcp_server/sandbox/` package with supervisor and adapter; `SandboxedPlugin` wraps instances with `CapabilitySet` (filesystem, network, subprocess, env_read). (`mcp_server/sandbox/supervisor.py`, `mcp_server/plugins/sandboxed_plugin.py`, `tests/security/test_plugin_sandbox.py`)
- **Metrics endpoint auth** (IF-0-P15-2): `/metrics` requires `Authorization: Bearer <token>` (app-level) or NetworkPolicy restriction (k8s-only). Wired via `require_auth("metrics")` middleware. (`mcp_server/security/security_middleware.py`, `mcp_server/api/gateway.py`)
- **Artifact attestation** (IF-0-P15-3): Published artifacts are signed with `gh attestation sign` and verified with `gh attestation verify` (requires `GITHUB_TOKEN` with `attestations:write` scope). Mode controlled by `MCP_ATTESTATION_MODE` (enforce/warn/skip). (`mcp_server/artifacts/attestation.py`, `mcp_server/artifacts/publisher.py`, `mcp_server/artifacts/artifact_download.py`)
- **Path traversal guard + token validator** (IF-0-P15-4): Search results filtered through `PathTraversalGuard.normalize_and_check(path, allowed_roots)` (controlled by `MCP_ALLOWED_ROOTS` env). Startup validates `GITHUB_TOKEN` for all five required scopes via `TokenValidator.validate_scopes()` (soft-fail default; hard-fail with `MCP_REQUIRE_TOKEN_SCOPES=1`). Rate-limit backoff on cross-repo artifact fetches. (`mcp_server/security/path_guard.py`, `mcp_server/security/token_validator.py`)

### Added (P14 — Multi-Repo Completeness + Schema Evolution)
- **Reranker wiring** (IF-0-P14-1): `CrossRepoCoordinator.__init__` now accepts an injected `IReranker` (`mcp_server/indexer/reranker.py`); falls back to `RerankerFactory.create_default()` with graceful degradation to `None`. (`mcp_server/dispatcher/cross_repo_coordinator.py`, `tests/test_cross_repo_reranker.py`)
- **Dependency graph** (IF-0-P14-2): New `mcp_server/dependency_graph/` package with `parsers.py`, `aggregator.py`, and ecosystem parsers (Python/npm/Go/Cargo). `_get_repository_dependencies` returns resolved repo IDs. (`mcp_server/dispatcher/cross_repo_coordinator.py`)
- **Schema migrator** (IF-0-P14-3): New `mcp_server/storage/schema_migrator.py` with `SchemaMigrator`, `UnknownSchemaVersionError`, and `SchemaMigrationError`. Artifact manifests carry `schema_version`; `check_compatibility` gates downloads by version. (`mcp_server/artifacts/artifact_download.py`)
- **Auto-delta artifacts** (IF-0-P14-4): New `mcp_server/artifacts/delta_policy.py` with `DeltaPolicy`/`DeltaDecision`. Publisher switches to delta mode when artifact exceeds `MCP_ARTIFACT_FULL_SIZE_LIMIT` (default 500 MB). `_get_chunk_ids_for_path` accepts `limit`/`offset` pagination. (`mcp_server/artifacts/publisher.py`, `mcp_server/artifacts/artifact_upload.py`)
- **Watcher sweep + rename atomicity** (IF-0-P14-5): New `mcp_server/watcher/sweeper.py::WatcherSweeper` runs full-tree scans every `MCP_WATCHER_SWEEP_MINUTES` (default 60) to recover dropped inotify/FSEvents events. `move_file` wrapped in `two_phase_commit`; raises `IndexingError` on semantic failure. (`mcp_server/dispatcher/dispatcher_enhanced.py`, `mcp_server/watcher_multi_repo.py`)

## [1.1.0] - 2026-04-14

### Security
- **#40** Removed hardcoded `JWT_SECRET_KEY` and `DEFAULT_ADMIN_PASSWORD` defaults from
  `gateway.py`. Server now raises `RuntimeError` at startup if either env var is unset,
  preventing silent production deployments with known-weak credentials.
  `docker-compose.yml` and `.env.example` updated to use env var substitution with no
  insecure literal fallbacks. (`mcp_server/gateway.py`, `docker-compose.yml`, `.env.example`)

### Fixed
- **#41** `get_index_status()` `symbols_count` field now returns the actual number of
  symbols stored for the file (was always `0`). Added `SQLiteStore.count_symbols_for_file()`
  and wired it into `IndexEngine.get_index_status()`.
  (`mcp_server/storage/sqlite_store.py`, `mcp_server/indexer/index_engine.py`)
- **#41** Reference storage in `_store_parse_result()` now calls `get_symbol()` +
  `store_reference()` instead of silently passing; references are persisted in
  `symbol_references` and queryable via `get_references()`.
  (`mcp_server/indexer/index_engine.py`)
- **#42** Removed broken `curl .../install-mcp.sh` line from README (script does not
  exist). Replaced silent TODO in `watcher_multi_repo._create_and_upload_artifact()` with
  an explicit `logger.warning` directing users to the CI workflow for artifact upload.
  (`README.md`, `mcp_server/watcher_multi_repo.py`)
- Windows CI compatibility: forward-slash path normalization in `SQLiteStore.store_file()`,
  `signal.SIGALRM` guard in `mcp_server_cli.py`, double-quoted git commit messages in
  tests, `>= 0` timing assertions for low-resolution Windows clocks.
  (`mcp_server/storage/sqlite_store.py`, `scripts/cli/mcp_server_cli.py`,
  `tests/test_utilities.py`, `tests/test_repository_management.py`,
  `tests/test_multi_repo_search.py`, `tests/test_dispatcher_advanced.py`)
- Benchmark scripts updated to current SQLiteStore/plugin API: replaced removed
  `store.add_symbol()` with `create_repository` + `store_file` + `store_symbol`, and
  replaced obsolete `plugin.extract_symbols()` with `plugin.indexFile()` with
  `IndexShard` dict-style access.
  (`benchmarks/symbol_lookup_benchmark.py`, `benchmarks/semantic_search_benchmark.py`,
  `benchmarks/indexing_speed_benchmark.py`)

### Added
- Backstage catalog registration (`catalog-info.yaml`) and standard repo layout
  (`docs/`, `mkdocs.yml`). (`04ea8ff`)
- Consiliency maintenance worker trigger workflow for scheduled index health checks.
  (`.github/workflows/`, `72f15a5`)

### Added
- Query-intent routing: symbol-pattern queries (`class Foo`, `def bar`, CamelCase,
  `snake_case`) route directly to the symbols table, bypassing BM25. Fixes retrieval for
  class/function lookups that previously returned wrong files.
  (`mcp_server/dispatcher/query_intent.py`, `dispatcher_enhanced.py`)
- `FlashRankReranker` and `CrossEncoderReranker` (OSS, lazy-loaded); all three rerankers
  share a unified sync interface. Configured via `RERANKER_TYPE` env var.
  (`mcp_server/dispatcher/reranker.py`)
- Matrix benchmark: 17-query suite covering all mode × embedding × reranker combinations.
  (`scripts/run_matrix_benchmark.py`)
- LLM chunk summarization: `ChunkWriter` / `LazyChunkWriter` / `ComprehensiveChunkWriter`;
  per-profile config via `summarization:` block in `code-index-mcp.profiles.yaml`.
  (`mcp_server/indexing/summarization.py`)
- Initial project structure with plugin-based architecture
- FastAPI-based MCP server implementation
- Python plugin with Jedi integration for advanced code analysis
- Tree-sitter wrapper for language parsing
- Semantic indexer with Voyage AI integration
- C4 architecture diagrams using Structurizr DSL
- Comprehensive documentation structure
- Plugin base class for language extensions
- File watcher skeleton for real-time updates
- Cloud sync stub implementation

### Changed
- Enhanced Python plugin with proper AST analysis
- Improved error handling in gateway endpoints
- Updated project documentation and README

### Added
- MCP `InitializeResult.instructions` field populated: every connecting client receives
  search-first guidance at handshake time, over any transport (stdio, SSE, HTTP).
  (`scripts/cli/mcp_server_cli.py`)
- `last_indexed` field added to `search_code` results, surfacing the index timestamp so
  agents can assess line-number freshness. (`scripts/cli/mcp_server_cli.py`,
  `mcp_server/storage/sqlite_store.py`)
- `FileWatcher` now auto-starts inside `initialize_services()` after the dispatcher is
  ready, so the index stays current without any manual setup. Stopped automatically in
  `main()` `finally` block on server exit. Only active when using `EnhancedDispatcher`
  (not BM25-only `SimpleDispatcher` mode). (`scripts/cli/mcp_server_cli.py`)
- Auto-index on first run: when no index exists, `initialize_services()` creates
  `.mcp-index/code_index.db` and indexes the repository in a background thread. The MCP
  server is immediately responsive; search results populate as indexing progresses.
  Set `MCP_AUTO_INDEX=false` to disable for large repos and run the `reindex` tool
  manually. (`scripts/cli/mcp_server_cli.py`)
- `search_code` responses now include `"indexing_in_progress": true` when the initial
  background index is still running, preventing agents from concluding "no results"
  prematurely while the index is being built. (`scripts/cli/mcp_server_cli.py`)
- `FileWatcher` start deferred until after background initial index completes, eliminating
  concurrent SQLite write contention between the bulk `index_directory()` pass and the
  watchdog event handler on first-run repos. (`scripts/cli/mcp_server_cli.py`)
- `.gitignore` entries for `.mcp-index/code_index.db-shm` and `.mcp-index/code_index.db-wal`
  (SQLite WAL mode sidecar files) added to `install.sh` and written automatically during
  auto-init so WAL files never appear as untracked. (`mcp-index-kit/install.sh`,
  `scripts/cli/mcp_server_cli.py`)
- `code-index-mcp.profiles.yaml` discovery now searches `MCP_PROFILES_PATH` env var →
  CWD → server package directory in that order. Previously the file was only found at CWD,
  so semantic profiles silently vanished when `cwd` was set to another repo. Fallback to the
  server's own installation means semantic search and summarization work out-of-the-box in
  any repo. (`mcp_server/config/settings.py`)
- `${VAR:default}` env-var substitution supported in all `base_url` fields of
  `code-index-mcp.profiles.yaml`. Set `VLLM_EMBEDDING_BASE_URL` or
  `VLLM_SUMMARIZATION_BASE_URL` to point at any server without editing the YAML.
  (`mcp_server/config/settings.py`, `code-index-mcp.profiles.yaml`)
- File-count guard before auto-index: if the target repo exceeds `MCP_AUTO_INDEX_MAX_FILES`
  (default 100 000), auto-indexing is skipped and a warning is logged. Prevents indefinite
  startup I/O on very large monorepos. (`scripts/cli/mcp_server_cli.py`)
- BM25 FTS auto-heal: on startup, if an existing index has tracked files but an empty
  `fts_code` table (e.g. after a migration or partial corruption), a background thread
  calls `rebuild_fts_code()` automatically. Previously the empty state persisted until
  a manual `reindex` tool call. (`scripts/cli/mcp_server_cli.py`)

### Fixed
- `scripts/cli/mcp_server_cli.py` was calling undefined `get_settings()` on every tool
  invocation, crashing the server before any tool could execute. Replaced with
  `Settings.from_environment()`. (`scripts/cli/mcp_server_cli.py`)
- `LazyChunkWriter.__init__` was missing the `summarization_config` parameter despite
  the base class `ChunkWriter` accepting it, causing a `TypeError` on every server
  startup. (`mcp_server/indexing/summarization.py`)
- File watcher `trigger_reindex()` now calls `remove_file()` before `index_file()`,
  preventing stale chunks from persisting when a file edit changes chunk boundaries.
  (`mcp_server/watcher.py`)
- `EnhancedDispatcher.remove_file()` now evicts `_file_cache` before SQLite deletion,
  preventing a skip-on-reindex race where an unchanged-hash file would be left absent
  from the index after a forced removal. (`mcp_server/dispatcher/dispatcher_enhanced.py`)
- `SQLiteStore.remove_file()` now deletes `symbol_trigrams` before `symbols`, fixing a
  FK constraint failure that silently left file rows in the DB on removal.
  (`mcp_server/storage/sqlite_store.py`)
- `SQLiteStore.remove_file()` now clears `fts_code` entries regardless of whether
  `file_id` was stored as an integer, absolute path, or relative path string.
  (`mcp_server/storage/sqlite_store.py`)
- `SQLiteStore.search_bm25()` now includes `last_modified` in result rows so the
  `last_indexed` field is non-null in search results. (`mcp_server/storage/sqlite_store.py`)
- Semantic rebuild (`_build_semantic_baseline`) now uses `IgnorePatternManager`, respecting
  `.gitignore` and `.mcp-index-ignore`. Previously indexed `test_workspace/` (20,803 Django
  fixture files), causing 7-hour rebuilds. (`mcp_server/cli/index_management.py`)
- Default ignore patterns expanded: `test_workspace/`, `test_repos/`, `vendor/`,
  `third_party/`, `baml_client/`, `*_pb2.py`, `*_pb2_grpc.py`.
  (`mcp_server/core/ignore_patterns.py`)
- `code-index-mcp.profiles.yaml` `base_url` now takes precedence over `OPENAI_API_BASE`
  env default (was reversed, routing oss_high embeddings to wrong endpoint).
  (`mcp_server/config/settings.py`)
- Corrected `oss_high` vLLM `base_url` from `127.0.0.1:8001` to `ai:8001`.
  (`code-index-mcp.profiles.yaml`)
- Resolved merge conflicts in treesitter_wrapper.py
- Fixed Python plugin implementation issues
- Tree-sitter byte-offset/char-offset mismatch in Python plugin: symbol names were corrupted in files
  containing multi-byte characters (e.g. em-dashes in docstrings) before the first class/function
  definition. Fixed by using `node.text.decode("utf-8")` in `plugin.py` and `plugin_semantic.py`.
- BM25/FTS path was bypassed when `semantic=True` but no Qdrant indexer was initialized. Fixed in
  `dispatcher_enhanced.py` so the FTS path runs whenever the semantic indexer is absent.
- Python plugin `_preindex()` now excludes `htmlcov`, `.venv`, `venv`, `node_modules`, `__pycache__`,
  `.git`, `dist`, `build` directories to prevent junk results from polluting in-memory indexes.

### Security
- Added input validation for file paths
- Implemented basic security checks in API endpoints
- Added secret detection patterns
