# Code Index MCP architecture

Implementation snapshot of December 2026. The support
matrix governs supported combinations. Multi-repository operation and STDIO
remain in controlled beta. A local regression test does not qualify a release.

## Level 1 — System context

```mermaid
C4Context
    Person(operator, "Developer", "Registers and synchronizes Git checkouts")
    System_Ext(agent, "MCP client", "Requests code context")
    System(indexer, "Code Index MCP", "Builds and queries local indexes")
    System_Ext(git, "Git", "Supplies the tracked branch and source snapshots")
    System_Ext(provider, "Optional model provider", "Embeds or reranks selected inputs")
    Rel(operator, indexer, "Uses the CLI or admin API")
    Rel(agent, indexer, "Calls MCP tools over STDIO")
    Rel(indexer, git, "Reads repository identity and revision")
    Rel(indexer, provider, "Requests configured model operations")
```

## Level 2 — Processes and data

```mermaid
C4Container
    Container(stdio, "STDIO server", "Python", "Primary tool interface")
    Container(admin, "Admin service", "FastAPI", "Optional HTTP diagnostics and operations")
    Container(cli, "mcp-index", "Python CLI", "Registration, synchronization and artifacts")
    Container(worker, "Language worker", "Sandboxed process", "Parses admitted source")
    ContainerDb(registry, "RepositoryRegistry", "Local state", "Recorded branches and published generations")
    ContainerDb(store, "Generation", "SQLite and FTS5", "Files, symbols, source, imported text and mappings")
    ContainerDb(qdrant, "Optional vectors", "Qdrant", "Semantic points by collection")
    Rel(stdio, registry, "Resolves checkouts, publishes a verified generation")
    Rel(admin, registry, "Resolves checkouts, publishes a verified generation")
    Rel(cli, registry, "Publishes a verified generation")
    Rel(cli, worker, "Requests parsing")
    Rel(stdio, worker, "Requests parsing")
    Rel(admin, worker, "Requests parsing")
    Rel(cli, store, "Writes staged rows")
    Rel(stdio, store, "Queries a leased generation, writes staged rows")
    Rel(admin, store, "Queries a leased generation, writes staged rows")
    Rel(stdio, qdrant, "Queries the active profile when requested")
    Rel(admin, qdrant, "Queries the active profile when requested")
```

The three entry points share Python implementation code. A deployment can
run STDIO alone. Explicit `lexical_only` prevents provider and reranker setup.
The Git common directory identifies the repository. A registration owns one
checkout, so a sibling worktree cannot silently borrow its results.

## Level 3 — Components

```mermaid
C4Component
    Component(tools, "STDIO handlers", "Python", "Protocol conversion and task handling")
    Component(gate, "HandshakeGate", "Python", "Optional client handshake")
    Component(client, "Search service", "Python", "execute_search_service: admission and final readiness")
    Component(resolver, "RepoResolver", "Python", "Resolves identity and readiness")
    Component(registry, "RepositoryRegistry", "Python", "Published generation and checkout")
    Component(stores, "StoreRegistry", "Python", "Manages generation leases")
    Component(ctx, "RepoContext", "Python", "Binds workspace, registration and store")
    Component(dispatcher, "EnhancedDispatcher", "Python", "Routes indexing, symbol lookup and search")
    Component(readers, "Search readers", "Python", "Lexical, fuzzy and semantic retrieval")
    Component(parser, "Plugin registry", "Python", "Selects the language worker")
    Component(poller, "RefPoller", "Python", "Observes the recorded branch")
    Component(multi_repo_watcher, "MultiRepositoryWatcher", "Python", "Coordinates admitted updates")
    Component(manager, "GitAwareIndexManager", "Python", "Builds and validates a staged generation")
    Rel(tools, gate, "Checks configured handshake")
    Rel(tools, client, "Executes searches")
    Rel(tools, resolver, "Resolves repository state")
    Rel(tools, dispatcher, "Looks up symbols")
    Rel(client, resolver, "Checks repository state")
    Rel(resolver, registry, "Reads the registration")
    Rel(resolver, stores, "Acquires a generation")
    Rel(stores, ctx, "Supplies the leased store")
    Rel(client, dispatcher, "Passes the bound context")
    Rel(dispatcher, readers, "Queries the selected generation")
    Rel(dispatcher, parser, "Requests admitted file parsing")
    Rel(poller, registry, "Reads the recorded branch")
    Rel(poller, manager, "Requests synchronization")
    Rel(multi_repo_watcher, manager, "Requests synchronization")
    Rel(manager, dispatcher, "Indexes the snapshot")
    Rel(manager, registry, "Publishes after validation")
```

### Write and query invariants

1. Tool paths outside configured roots return `path_outside_allowed_roots`.
   Synchronization checks the recorded branch and admission policy. A failed
   change inventory requires recomputation. A scoped request cannot advance
   an unrelated snapshot. Publication validates admitted source paths, hashes
   and lexical coverage while retaining imported documents.
2. A search uses the selected repository root. Literal lexical terms are
   quoted for FTS5. An unsupported combination or failed reader reports an
   error. Only a successful search can report a genuine miss. Metadata,
   highlight, span and reranking text follow the same selected chunk.
3. Explicit semantic retrieval checks the configured profile and each live
   mapping. The HTTP hybrid engine may combine lexical and fuzzy candidates.
   An incomplete result must not enter the cache. A semantic request cannot
   use that cache to bypass readiness.
4. Recheck readiness immediately before returning hits **and** misses.
   During the narrow tracked-commit rebuild window, Python and STDIO can
   identify a served stale generation explicitly. HTTP requires ready state.
   Other unavailable reads use `index_unavailable` with `native_search` guidance
   or the corresponding HTTP refusal.

### Dependability and limitations

`EnhancedDispatcher` first uses stored symbols. With an extension hint,
`run_gated_fallback` limits eligible plugins and bounds the caller's wait.
Without a hint it returns immediately. Historical C tree-sitter traversal
stalls still matter because a timeout does not terminate running thread work.
Verify parser availability and worker cleanup separately from lookup latency.
