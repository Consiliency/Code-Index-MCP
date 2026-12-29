# Architecture Overview

This file documents high-level architectural decisions for Code-Index-MCP.  It is
extended as significant design decisions are made.  For phase-level implementation
details see `specs/phase-plans-v1.md`.

---

## Concurrency & Multi-Instance Safety (P17)

Added in P17 — Durability & Multi-Instance Safety.

### Registry flock protocol

`RepositoryRegistry` (`mcp_server/storage/repository_registry.py`) loads and changes
the registry inside a transaction that holds a **POSIX advisory lock**.

- Lock file: the registry path with its suffix replaced by `.lock`, mode `0o600`. For the
  default registry `~/.mcp/repository_registry.json` that is `~/.mcp/repository_registry.lock`.
- Lock type: blocking `fcntl.flock`, `LOCK_EX` for writers and `LOCK_SH` for readers.
- Each transaction re-reads the on-disk JSON after acquiring the lock. A changed registry is
  written to a temporary file, synced and renamed over the old one.
- `save()` applies only the fields changed in memory since the last read. It skips a
  repository that was unregistered or registered again in the meantime.
- The flock is released by the kernel on process exit (including crash), so there is no
  permanent lock-file cleanup needed after an abnormal termination.
- Boundary: this protocol is safe for **same-host** processes only.  NFS/cross-host
  advisory locks are not reliable and are not supported.

See `docs/operations/multi-instance.md` for the full operator runbook.

### Singleton reset rule

`initialize_stateless_services()` calls `reset_process_singletons()` (both in
`mcp_server/cli/bootstrap.py`) before any manager is constructed.  It
nulls eight module-level singletons so that re-initialization in the same Python process
(test teardown, hot-reload, fork) yields fresh, independent managers rather than
inheriting stale state from a previous initialization cycle.  The Prometheus exporter is
not reset: it lives as long as the process.

This is the authoritative reset point — callers must not null these attributes
individually; they must call `initialize_stateless_services()`.

### Ref-poller edge-case semantics

`RefPoller` (`mcp_server/watcher/ref_poller.py`) compares the tip of the tracked branch with
the last indexed commit:

1. **Detached HEAD, or another branch checked out** — the poll skips the repository.
2. **Tracked branch missing** (for example renamed) — the poll logs a warning and skips the
   repository.
3. **Force-push** — the last indexed commit is not an ancestor of the new tip. The poller
   calls `enqueue_full_rescan(repo_id)` on the `GitAwareIndexManager`, which rebuilds the
   index from scratch.

A normal fast-forward is indexed incrementally.  A build that keeps failing is retried with
growing waits of at most 30 minutes.

### ENOSPC → read-only store

When SQLite reports `database or disk is full` or `disk I/O error`, `SQLiteStore`
(`mcp_server/storage/sqlite_store.py`) transitions to **read-only mode**:

- Writes that check the flag, such as `store_file()` and code-chunk writes, raise
  `TransientArtifactError("store is read-only after ENOSPC")`. Some write methods, such as
  `store_symbol()`, do not check it.
- The `mcp_storage_readonly_total` Prometheus counter is incremented.
- Read operations continue to succeed — the server keeps serving search queries.
- The flag is in memory, belongs to one open store and is never cleared. Free disk space, then
  restart the server. A newly published index generation also opens a new store without the flag.
