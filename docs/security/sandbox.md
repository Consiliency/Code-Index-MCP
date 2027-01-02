# Plugin Worker Capability Guards

Plugin workers run in separate processes over versioned JSON-line IPC.
Capability guards are **cooperative defense in depth, not an OS-enforced
hostile-plugin sandbox**. Only trusted, reviewed plugin code is supported.

## Capability Model

`CapabilitySet` defines `fs_read` and `fs_write` path roots, `env_allow`
names, a boolean `network` flag, `sqlite` (`none` or `readonly`), CPU seconds
and memory MiB. SQLite defaults to none; memory defaults to 2048 MiB.
Worker startup imports and constructs the trusted plugin before enabling the
filesystem wrappers.

Workers start in Python isolated mode (`-I`): `PYTHON*` variables such as
`PYTHONPATH`, the user site and the working directory never reach `sys.path`,
so an indexed checkout or inherited environment containing a top-level
`mcp_server` package cannot replace the worker. A small bootstrap pins
`mcp_server` to the package directory the host imported (installed, user-site,
editable or source checkout). The directory holding that package is only ever
appended to `sys.path`, after the standard library and installed packages, so
a module beside it (for example a `dataclasses.py` in a user-site
`site-packages`) cannot shadow them. When the default path would resolve
`mcp_server` elsewhere, the bootstrap loads it from that directory alone, and
every `mcp_server.*` submodule resolves only through the pinned package. If
the package cannot be found there, the worker exits before running anything.
Plugin modules must therefore be importable from site-packages or beside the
host's `mcp_server` package; modules reachable only through `PYTHONPATH` are
not loaded.

Supported Python filesystem forms include builtins/io/pathlib opens, string,
Path and byte paths, and resolvable descriptors, including `os.open(dir_fd=...)`.
Canonical paths must remain within their declared read/write roots. Only that
worker's own scratch directory is implicitly writable/readable; other files
under the system temporary directory are not exempt. Standard streams remain
available for IPC. Descriptor guards require resolvable OS descriptor paths
and deny unsupported descriptors.

Readonly SQLite connections handle string, Path, byte and file-URI inputs,
enforce declared read roots and override writable URI modes. Both
`sqlite3.connect` and `sqlite3.dbapi2.connect` are guarded. ATTACH is denied,
so a readonly connection cannot attach a writable database. Unknown SQLite
capabilities and non-boolean network values in capability JSON are rejected.

With `network: false`, the worker also loads tree-sitter grammars from the
local cache only, because tree-sitter-language-pack downloads from native code
that the socket patch cannot see. The worker points the pack's manifest URL at
an unknown-scheme sentinel that fails before a socket exists, and refuses with
`DownloadError` any grammar that is not already extracted in the host cache or
the shared libs directory. A cold cache fails the plugin load without a
connection and without writing the host cache. This guard is cooperative: a
plugin that calls the pack's native module or loader classes directly, or that
changes its environment (for example clearing the manifest URL), is outside it
and can write the cache or download. See
[Parser stack and grammar cache](../SUPPORT_MATRIX.md#parser-stack-and-grammar-cache).

## Limits

These Python wrappers do not contain deliberately malicious plugins.
Native extensions, existing/pre-imported handles, alternate filesystem APIs,
subprocesses, monkey-patching and filesystem races can bypass cooperative
wrappers. The network patch is also cooperative, not a network namespace or
firewall. Environment filtering is not protection against a malicious child
or native code. Do not rely on these guards to execute untrusted code or to
protect secrets from an adversarial plugin. OS/container isolation is a
separate operator responsibility.

The CPU limit (`cpu_seconds`, 30 by default) and the memory limit are system
limits, set where the platform has them; Windows has neither. The system counts
CPU time over a worker's whole life and ends the worker at the limit, which
plugin code cannot raise without privileges. The size of a repository does not count: between two
requests, the host replaces a worker that has used a third of the limit. A
request, such as indexing one file, therefore has at least about 20 of the 30
seconds and never more than 30. On a machine where starting a worker takes more
than 5 CPU seconds, the share is twice the start, and a request can have less.
The limit holds for one worker, not for the sum over all workers of a build.
With `MCP_PLUGIN_SANDBOX_DISABLE=1` there is no such limit and no request deadline:
a file that its plugin reads for very long holds up the whole build.

A new worker is bound like the old one but has none of the files that the old one
held in memory. What a plugin returns for a file must therefore not depend on the
files before it, or the stored index would depend on when workers are replaced.

Resource limits are platform-dependent. Worker IPC enforces a 16 MiB envelope
limit and request deadlines; lifecycle acceptance is recorded in the SAFETY
receipt. A Python timeout alone does not prove a worker or indexing thread
has stopped.

## Default-On Operation

Workers remain default-on. `MCP_PLUGIN_SANDBOX_DISABLE=1` opts into in-process
execution and removes this defense in depth. No opt-out is needed for supported
plugins. See [the support matrix](../SUPPORT_MATRIX.md) for actual language
support; registry membership does not establish sandbox availability.

Availability states are `enabled`, `unsupported` and `missing_extra`. A worker
that fails to start reports `load_error`, `missing_extra` or `unsupported`.
Registry-only languages without a supported
worker module remain unsupported in default mode. Known dependency failures
include language, required extras and remediation metadata. For example,
Java analysis requires `uv sync --locked --extra java`, with every other
extra you use (`uv sync` removes the others), or
`pip install 'index-it-mcp[java]'` without a checkout; without it a sync
leaves the Java files out and says so. C# accepts `c_sharp` and `csharp`.

See the [P18 upgrade notes](../operations/p18-upgrade.md) for historical
default-on migration steps; the current capability limits above are authoritative.
