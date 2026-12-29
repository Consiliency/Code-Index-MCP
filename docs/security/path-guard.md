# Path Traversal Guard

## Overview

`MCP_ALLOWED_ROOTS` limits the paths that a client may name and the files that answers may show. It does not hide or lock registered repositories; see [Limits](#limits). What changed since version 1.6.0 is under "Unreleased" in [CHANGELOG.md](../../CHANGELOG.md).

## Mechanism

A path is allowed if it lies inside one of the roots after `.`, `..` and symbolic links are resolved. A relative path in an index belongs to its repository. The checks are in `mcp_server/security/path_allowlist.py` and `mcp_server/security/path_guard.py`.

## Where It Applies

**Answers.** Files outside the roots are left out, whether the repository was selected by path, name or ID:

- **HTTP**: `/search`, `/search/term/{term}/stats`, `/symbol` and the `/graph` routes. `/graph/search` also leaves out `score`.
- **STDIO tools**: `search_code`, `symbol_lookup` and `summarize_sample`.
- **Python client**: `search_code` and `symbol_lookup`.

If nothing is left, the answer looks like any search without a match. The message of `search_code` and `symbol_lookup` then says that `MCP_ALLOWED_ROOTS` is set.

**Paths from a client.** A path outside the roots is refused with the code `path_outside_allowed_roots`:

- **HTTP**: `POST /reindex` with `path`, and `POST /graph/initialize` with a list of files. The status is 403.
- **STDIO tools**: `symbol_lookup`, `search_code`, `reindex`, `write_summaries` and `summarize_sample`.

The same rules hold with `MCP_USE_SIMPLE_DISPATCHER=true`.

## Configuration

Set the list of allowed roots via the `MCP_ALLOWED_ROOTS` environment variable:

```bash
export MCP_ALLOWED_ROOTS="/home/user/repo1:/home/user/repo2:/var/indexed-code"
```

Paths are separated by the OS path separator (`os.pathsep`; `:` on Unix, `;` on Windows).
Comma-separated values are accepted as a legacy fallback, but new automation
should use the OS separator.

## Fallback Behavior

If `MCP_ALLOWED_ROOTS` is unset or empty:

- **Answers** are not limited, over HTTP, STDIO or in the Python client.
- **HTTP gateway**: the guard is off and gives **no protection**.
- **STDIO tools**: a path from a client must lie inside `MCP_WORKSPACE_ROOT`, or the working directory if that is unset too.

## Effect On Searches

- A text search reads its first 1000 hits, or as many as its limit if that is higher, and then drops the files outside the roots. It does so even if nothing has to be dropped, and is slower for that. An allowed file that ranks lower can be missed.
- Words are weighed over the whole index, so the order of results can depend on files outside the roots.
- Semantic search asks the vector store only for allowed files. A vector that was stored without the path of its file is left out.

## Limits

- A registered repository outside the roots can still be selected by name or ID. `reindex` and `write_summaries` work on it, and `write_summaries` sends its text to the summary provider.
- Readiness details show the path where a repository is registered, and status totals count all its files.
- `reindex` and `get_status` of the Python client do not read the variable.
- The STDIO refusal contains the resolved path and the list of allowed roots.
- The guard does not stop a client from guessing paths.

## Recommended Usage

For multi-repo deployments:
1. List all repository roots in `MCP_ALLOWED_ROOTS`.
2. Use absolute paths.
3. Update the list when you add or remove a repository. Unregister a repository that clients must not use.
