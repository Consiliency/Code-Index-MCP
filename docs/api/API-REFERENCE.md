# Code-Index-MCP API Reference

> **Status**: This reference describes the HTTP gateway and the Python client on
> `main`. What changed since version `1.6.0` is under "Unreleased" in
> [CHANGELOG.md](../../CHANGELOG.md).

## Overview

`mcp-index serve` starts a FastAPI gateway for administration, diagnostics and
scripting. It is not an MCP transport. MCP clients use `mcp-index stdio`.

## Base URL

The gateway listens on `http://127.0.0.1:8765` by default. Change this with
`--host` and `--port`, or with `MCP_SERVER_HOST` and `MCP_SERVER_PORT`. The
container image and a direct `uvicorn mcp_server.gateway:app` use port 8000.

The gateway does not start without these two environment variables:
- `JWT_SECRET_KEY`: at least 32 characters
- `DEFAULT_ADMIN_PASSWORD`: at least 8 characters, from three of these groups:
  uppercase letters, lowercase letters, digits, special characters

## Authentication

Log in, then send the access token with every request that is not public:

```http
Authorization: Bearer <access_token>
```

At startup the gateway creates the user `admin` with `DEFAULT_ADMIN_PASSWORD`.
Accounts and refresh tokens are kept in memory, so a restart removes accounts
that were added and ends all sessions.

The "Access" columns below mean:
- **public**: no token
- **account**: any logged-in user
- **admin**: a user with the role `admin`

## Repository Selection

These endpoints work on one registered repository: `/symbol`, `/search`,
`/search/term/{term}/stats`, `/search/optimize`, `/search/rebuild`, `/status`,
`/reindex` and `/graph/*`. Select it by name, ID or path with the `X-Repo-Id`
header or the `repository` query parameter. The header wins. Without either, the gateway uses
its own working directory. If the index of the repository is not ready, the
answer is HTTP 503 with a `detail` object that contains `code`, `readiness` and
`safe_fallback: "native_search"`. Exceptions: `/status` without a selector still
answers, and `/reindex` without `path` rebuilds a missing, stale or damaged index.

If the index is ready but lacks something, `/search`, `/symbol` and `/graph/search`
answers have an `X-Index-Coverage` header, empty answers too. Then "not found" may only mean "not
indexed", so search natively as well. The value is one line of ASCII JSON:

```http
X-Index-Coverage: {"state": "degraded", "incomplete_file_count": 1, "incomplete_files": ["docs/deep.md"]}
```

- `unavailable_languages` and `deferred_files`: languages left out because their
  grammar or a package is missing, and how many files that is. Without the C++
  grammar that includes C++ `.h` files, which are read as C until it is there
- `missing_extras`: the missing packages, such as `javalang` of the `java` extra
- `incomplete_file_count` and `incomplete_files`: files that could not be parsed.
  Text search finds them, but symbols and semantic results are missing. The count
  is exact; at most 5 are named, and none outside `MCP_ALLOWED_ROOTS`
- `old_name_file_count`: Rust, Swift, Kotlin, C#, Java, Dart and C/C++ files whose symbols an older
  version may have stored wrongly or not at all. `/symbol` can miss them, or give a wrong
  kind or line, until the next sync
- `unreadable`: `true` if another version recorded the gaps in an unknown form

Fields without a value are left out. A complete index has no such header.

If `MCP_ALLOWED_ROOTS` is set, `/symbol`, `/search`, `/search/term/{term}/stats`
and the `/graph` routes leave out files outside it. See
[the path guard](../security/path-guard.md).

## API Endpoints

The running gateway lists every parameter at `/docs`.

### Authentication Endpoints

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `POST /api/v1/auth/login` | public | Get an access token and a refresh token |
| `POST /api/v1/auth/refresh` | public | Get a new access token |
| `POST /api/v1/auth/logout` | account | Revoke a refresh token |
| `GET /api/v1/auth/me` | account | Show the current user |
| `POST /api/v1/auth/register` | admin | Create a user with the role `user` |
| `GET /api/v1/security/events` | admin | List recent security events; `limit` defaults to 100 |

#### POST /api/v1/auth/login

**Request body:**
```json
{
  "username": "admin",
  "password": "your-password"
}
```

**Response (200 OK):**
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "bearer",
  "expires_in": 1800,
  "user": {
    "id": "user-id",
    "username": "admin",
    "role": "admin",
    "permissions": ["read", "write", "delete", "execute", "admin"]
  }
}
```

An access token is valid for 30 minutes (`ACCESS_TOKEN_EXPIRE_MINUTES`), a
refresh token for 7 days (`REFRESH_TOKEN_EXPIRE_DAYS`). Every failed login
returns HTTP 401 with `{"detail": "Authentication failed"}`. Five failures in a
row lock the account for 15 minutes (`MAX_LOGIN_ATTEMPTS`,
`LOCKOUT_DURATION_MINUTES`).

#### POST /api/v1/auth/refresh

Get a new access token. Send the refresh token as the only field of a JSON body.

**Request Body:**
```json
{
  "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."
}
```

**Response (200 OK):**
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "bearer",
  "expires_in": 1800
}
```

**Errors:** 400 with the code `refresh_token_in_url` if the URL contains
`refresh_token`, 422 with `invalid_refresh_body` if the body is missing, is not a
JSON object or has another field, 401 if the token is invalid, expired or revoked.

#### POST /api/v1/auth/logout

Revoke a refresh token. The access token stays valid until it expires.

**Headers:** `Authorization: Bearer <access_token>`

**Request body:** optional. To revoke the refresh token, send the same JSON object
as for `/api/v1/auth/refresh`; without it, nothing is revoked. A token in the URL
and any other body are refused as there.

**Response (200 OK):**
```json
{
  "message": "Successfully logged out"
}
```

#### GET /api/v1/auth/me

Returns `id`, `username`, `email`, `role`, `permissions`, `is_active`,
`created_at` and `last_login` of the account. `email` and `last_login` can be
`null`.

#### POST /api/v1/auth/register

The JSON body contains `username` and `password`. `email` is an optional query
parameter. The password rules of `DEFAULT_ADMIN_PASSWORD` apply. The response
(HTTP 200) contains `message` and `user`.

### Code Search and Symbol Lookup

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `GET /symbol` | account | Look up one symbol definition |
| `GET /search` | account | Search code |
| `GET /search/capabilities` | account | Show the available search modes |
| `GET /search/config` | account | Show the hybrid search settings |
| `PUT /search/config/weights` | admin | Set `bm25`, `semantic` and `fuzzy` weights |
| `PUT /search/config/methods` | admin | Turn `bm25` or `fuzzy` on or off; `semantic=true` returns 409 |
| `GET /search/statistics` | account | Show search statistics |
| `GET /search/term/{term}/stats` | account | Show index statistics for a term |
| `POST /search/optimize` | admin | Optimize the search tables |
| `POST /search/rebuild` | admin | Rebuild search tables; `index_type` is `all`, `bm25`, `fuzzy` or `semantic` (`semantic` rebuilds nothing) |

#### GET /symbol

Look up a symbol definition in the selected repository.

**Query parameters:**
- `symbol` (string, required): The symbol name to look up
- `repository` (string, optional): Registered repository

**Example:**
```bash
curl -H "Authorization: Bearer <token>" \
  "http://127.0.0.1:8765/symbol?symbol=MyClass"
```

**Response (200 OK):**
```json
{
  "symbol": "MyClass",
  "kind": "class",
  "language": "python",
  "signature": "class MyClass(BaseClass):",
  "doc": "A sample class for demonstration",
  "defined_in": "/path/to/file.py",
  "start_line": 42,
  "end_line": 58,
  "span": [0, 7]
}
```

If no definition is found, or none inside `MCP_ALLOWED_ROOTS`, the response is
`null` with HTTP 200.

#### GET /search

Search for code patterns, symbols or text in the selected repository.

**Query parameters:**
- `q` (string, required): Search query
- `repository` (string, optional): Registered repository
- `mode` selects `auto` (default), `classic`, `bm25`, `semantic`, `fuzzy` or `hybrid`.
- `language` matches the indexed language exactly.
- `file_filter` matches a substring of the indexed path using SQLite LIKE
  semantics. The wildcards `%` and `_` apply.
- `limit` is the maximum number of results and defaults to 20.
- `semantic` (boolean, optional): `true` is the same as `mode=semantic`. With
  `hybrid`, `bm25` or `fuzzy` it returns HTTP 400.
- `source_type` (string, optional): `friction` for stored friction markers or
  `history` for metadata-only issue history documents, which only text search finds
- `friction_categories` (string, optional): comma-separated subset of
  `todo,fixme,hack,workaround,wish,extraction_hint`
- `history_labels` (string, optional): comma-separated history labels
- `history_repos` (string, optional): comma-separated owner/repo filters for
  history issue documents
- `include_source_metadata` (boolean, optional): include
  `search_source_metadata.v1` on returned results

Use `auto` or `bm25` for language and path filters. The server applies them
before limiting results. Source filters and source metadata require `classic`,
`semantic` or automatic routing. Combining both filter families, choosing an
incompatible mode or using `file_path`, `symbol_type` or `offset` returns HTTP
400 with `unsupported_search_filters`. The server returns a list of matches.
An empty list means the search completed without a match.

Unfiltered lexical searches keep the legacy result shape. Unknown friction
categories return a metadata-only validation error rather than an empty result.
History ingestion is explicit through `mcp-index history ingest`, is
fixture-backed in tests, and does not persist raw issue bodies by default.

#### Python client (beta local API)

The supported programmatic import path is `mcp_server.client`. Use it for local
scripts and applications that can access the same registered checkout and
SQLite-backed index directly. MCP tools remain the preferred LLM surface.

```python
from mcp_server.client import open_client
from mcp_server.client_types import ClientSearchOptions

with open_client(workspace_root="/path/to/repo") as client:
    search = client.search_code(
        ClientSearchOptions(
            query="TODO",
            source_type="friction",
            friction_categories=("todo",),
            include_source_metadata=True,
        )
    )
    status = client.get_status()
```

Supported local client calls:
- `search_code(ClientSearchOptions(...))`
- `symbol_lookup(symbol, repository=...)`
- `reindex(path=..., repository=...)`
- `get_status(repository=...)`

The client shares readiness-aware search behavior with MCP `search_code`. A
non-ready repo returns typed `index_unavailable` data with
`safe_fallback="native_search"`. `search_code` and `symbol_lookup` leave out files
outside `MCP_ALLOWED_ROOTS` if it is set; `reindex` and `get_status` do not read
it. This beta client is intentionally local-only:
no remote service client is supported here.

**Example:**
```bash
curl -H "Authorization: Bearer <token>" \
  "http://127.0.0.1:8765/search?q=user+authentication&language=python&limit=10"
```

**Example response (200 OK)**

```json
[
  {
    "file": "/src/auth.py",
    "start_line": 1,
    "end_line": 1,
    "snippet": "1: # <mark>user</mark> <mark>authentication</mark>"
  }
]
```

#### Semantic search

Use `GET /search?mode=semantic&q=find+functions+that+validate+email+addresses`.
This requires an available semantic index for the selected repository.
A semantic readiness failure returns HTTP 503. A failed semantic query
returns HTTP 500.

### Plugin Management

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `GET /plugins` | account | List the plugins of the gateway's plugin manager |
| `POST /plugins/{plugin_name}/reload` | admin | Reload a plugin |
| `POST /plugins/{plugin_name}/enable` | admin | Enable a plugin |
| `POST /plugins/{plugin_name}/disable` | admin | Disable a plugin |

The gateway does not register its language plugins with this manager. In version
1.6.0 the list is therefore empty and the three `POST` endpoints return HTTP 500.

### Indexing

#### POST /reindex

Rebuild the index of the selected repository. **Access:** account

**Query parameters:**
- `path` (string, optional): Index only this existing file or directory of the
  repository. This needs a ready index. Without it, the whole index is rebuilt.
- `repository` (string, optional): Registered repository

The request returns when the work is finished. There is no job to query.

**Response (200 OK):** `status` is `completed`. A full rebuild adds
`mode: "staged_full"`, `indexed_files` and `commit`. With `path`, the response
contains `status` and `message`.

**Errors:** 403 for a path outside the repository or `MCP_ALLOWED_ROOTS`, 404 for a missing path, 409
if the rebuild was refused or failed, 500 if indexing `path` failed, 503 if the
repository is not available. After a failure the previous index stays in service if
it was ready before, its file was not changed and it matches the current commit.

### System Status and Health

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `GET /health` | public | Returns `status`, `service` and `timestamp` |
| `GET /ready` | public | 200 when the gateway is initialized, otherwise 503 |
| `GET /liveness` | public | Returns `{"status": "ok"}` |
| `GET /health/detailed` | admin | Overall health and the result of every component check |
| `GET /health/{component}` | admin | One component: `system`, `memory`, `disk`, `database` or `plugins` |
| `GET /status` | account | Server, index and repository status |

#### GET /status

The response contains `status`, `plugins` (a number), `indexed_files` (`total`
and `by_language`), `database`, `cache`, `search_capabilities`,
`profile_hydration`, `semantic_setup`, `language_detection`, `repositories` and
`version`, the package version.

### Metrics

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `GET /metrics` | admin | Metrics in Prometheus text format |
| `GET /metrics/json` | account | Metrics as JSON |

### Cache Management

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `GET /cache/stats` | account | Show cache statistics |
| `POST /cache/clear` | admin | Remove all entries |
| `POST /cache/invalidate` | admin | Remove entries by tag; the body is a JSON list of tags |
| `POST /cache/invalidate/files` | admin | Remove entries by file; the body is a JSON list of paths |
| `POST /cache/invalidate/semantic` | admin | Remove semantic search entries |
| `POST /cache/cleanup` | admin | Remove expired entries |
| `POST /cache/warm` | admin | Placeholder: stores a dummy value for each key |

### Graph

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `GET /graph/status` | account | Show whether graph features are available |
| `GET /graph/dependencies/{symbol}` | account | What a symbol depends on; `max_depth` defaults to 3 |
| `GET /graph/dependents/{symbol}` | account | What depends on a symbol; `max_depth` defaults to 3 |
| `GET /graph/hotspots` | account | Highly connected symbols; `top_n` defaults to 10 |
| `GET /graph/search` | account | Search with related code; requires `q`. No `score` while `MCP_ALLOWED_ROOTS` is set |
| `POST /graph/context` | account | Select context; the JSON body contains the list `symbols` |
| `POST /graph/initialize` | admin | Build the graph; the optional body is a JSON list of file paths. 403 if one is outside `MCP_ALLOWED_ROOTS` |

## Error Responses

An error has an HTTP status code and a `detail` field. `detail` is a text or an
object. Objects usually contain `code` or `error`:

```json
{
  "detail": {
    "code": "unsupported_search_filters"
  }
}
```

- **400**: Invalid request. Also returned if the path or the query contains `..`
  or script text such as `<script`.
- **401**: Missing, invalid or expired token
- **403**: The account may not use this endpoint
- **404**: Unknown endpoint or path
- **409**: Refused, for example because the index is being rebuilt
- **413**: Request body larger than 10 MiB
- **415**: Unsupported content type
- **422**: Missing or invalid parameter; `detail` is a list. For the body of
  `/api/v1/auth/refresh` and `/api/v1/auth/logout` it is an object
- **429**: Rate limit exceeded
- **500**: Internal error
- **503**: The gateway or the selected index is not ready

## Rate Limiting

Each client address may send 100 requests per minute, over all endpoints. Change
this with `RATE_LIMIT_REQUESTS` and `RATE_LIMIT_WINDOW_MINUTES`. Above the limit
the gateway returns HTTP 429. It sends no rate limit headers.

## OpenAPI Specification

The gateway serves these pages without a token:

- **Swagger UI**: `/docs`
- **ReDoc**: `/redoc`
- **OpenAPI JSON**: `/openapi.json`
