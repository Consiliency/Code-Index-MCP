# Multi-Instance Operations Runbook

This document covers running two or more `Code-Index-MCP` server processes against the
same registry file on the same host — and what to do when a process crashes while holding
a lock.

> **Scope**: Two MCP server processes on the **same host** sharing a single
> `repository_registry.json` file are fully supported.  Cross-host multi-instance (NFS,
> distributed filesystems, shared network mounts) is **not supported** and is not
> safe with the file-based flock protocol described here.

---

## 1. File-locking protocol

`RepositoryRegistry` takes a POSIX advisory lock for every read and every change of the
registry file (default `~/.mcp/repository_registry.json`, or `MCP_REPO_REGISTRY`).

| Detail | Value |
|---|---|
| Lock file | The registry path with the suffix `.lock` instead of `.json`: `repository_registry.lock` |
| Lock type | `fcntl.LOCK_EX` (blocking exclusive) for changes and at startup, `fcntl.LOCK_SH` for other reads |
| File mode | `0o600` (owner read/write only) |
| Unlock | `fcntl.LOCK_UN` in a `finally` block — always released |

**Write protocol**

1. Open the lock file and wait for `LOCK_EX`.
2. Read the on-disk JSON again, so that changes of other processes are included.
3. Apply the change. `save()` applies only the entries and fields that this process
   changed or removed since its last read; other changes on disk are kept.
4. Write to a temporary file `repository_registry.json.<random>` in the same directory,
   `fsync` it, then rename it to the final path (atomic).
5. Unlock and close, always in the `finally` block.

This prevents the lost-write hazard: if two processes change different entries or fields
at the same time, both changes are preserved.

---

## 2. Singleton reset semantics

`reset_process_singletons()` (`mcp_server/cli/bootstrap.py`) is called at the top of
`initialize_stateless_services()` before any service is constructed.  It nulls eight
module-level singletons:

| Module | Attribute nulled |
|---|---|
| `mcp_server.gateway` | `_repo_registry` |
| `mcp_server.plugin_system.loader` | `_loader` |
| `mcp_server.plugin_system.discovery` | `_discovery` |
| `mcp_server.plugin_system.config` | `_config_manager` |
| `mcp_server.plugins.memory_aware_manager` | `_manager_instance` |
| `mcp_server.storage.multi_repo_manager` | `_manager_instance` |
| `mcp_server.dispatcher.cross_repo_coordinator` | `_coordinator_instance` |
| `mcp_server.plugins.repository_plugin_loader` | `_loader_instance` |

The Prometheus exporter is not reset: metrics live as long as the process.

**Why this matters for multi-instance**: each process initializes fresh managers from
its own environment.  There is no shared in-memory state between processes; the only
shared state is the registry file (serialized via flock), the index files of each repository
and, if configured, a Qdrant server. Index writers of all processes take turns through
`<checkout>/.mcp-index/writer.lock`.

---

## 3. Disaster recovery — process crash while holding the lock

POSIX advisory flocks (`fcntl.flock`) are automatically released by the kernel when the
file descriptor is closed or the process exits, including abnormal termination (SIGKILL,
OOM kill, crash).

**Recovery procedure**

1. **Do nothing** — the OS cleans up the flock.  The next call to `save()` from any
   surviving process will successfully acquire `LOCK_EX` and proceed.
2. Verify the lock is gone: `flock --exclusive --nonblock ~/.mcp/repository_registry.lock echo ok`
   should succeed immediately after the crashed process exits.
3. A crash during a write can leave a temporary file `repository_registry.json.<random>`
   beside the registry.  The registry itself is intact, because the rename is atomic.
   Remove the leftover while no process uses the registry.
4. Restart the server process normally.

**The `.lock` file itself**: leave it in place.  It is never in the way, and removing it
while processes run can let two of them write at the same time.

---

## 4. Boundary conditions

| Scenario | Supported? | Notes |
|---|---|---|
| Two processes, same host, same registry file | Yes | flock serializes writes; reads take a shared lock |
| Same process, re-init via `initialize_stateless_services` | Yes | `reset_process_singletons` ensures clean slate |
| Disk full or disk I/O error during an index write | Reads only | The store becomes read-only; reads continue. Free space or fix the disk, then restart the server; see `ARCHITECTURE.md`, "ENOSPC → read-only store" |
| Cross-host NFS share | **No** | NFS advisory locks are unreliable; not supported |
| Distributed store (etcd/Redis) | **No** | Out of scope; file-based registry only |

---

## See also

- `mcp_server/storage/repository_registry.py` — `save()` implementation
- `mcp_server/cli/bootstrap.py` — `reset_process_singletons()`, `initialize_stateless_services()`
- `ARCHITECTURE.md` — Concurrency & Multi-Instance Safety section
