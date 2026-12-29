# Monitoring

The server exports Prometheus metrics. The repository also holds a sample Grafana
dashboard and sample alert rules; most of them ask for metrics that the server does not
fill yet (see below).

## Endpoints

| Source | Address | Access |
|---|---|---|
| HTTP gateway, Prometheus format | `/metrics` | Bearer token of an admin |
| HTTP gateway, JSON (a separate set of metrics, `mcp_server_…`) | `/metrics/json` | Bearer token with READ permission |
| STDIO server, Prometheus format | `http://127.0.0.1:$MCP_METRICS_PORT/metrics` | No login; loopback only; off unless `MCP_METRICS_PORT` is set |

The Prometheus format needs the package `prometheus-client` (extras `semantic` and
`production`). Without it `/metrics` answers 200 with an empty body, and the STDIO server
starts no listener.

With `mcp-index serve` (default port 8765; the Compose files use 8000):

```bash
TOKEN=$(curl -s -X POST http://localhost:8765/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username": "admin", "password": "<password>"}' | jq -r .access_token)

curl -H "Authorization: Bearer $TOKEN" http://localhost:8765/metrics
curl -H "Authorization: Bearer $TOKEN" http://localhost:8765/metrics/json
```

## Metrics with values

**Gateway**
- `mcp_memory_usage_bytes`, `mcp_cpu_usage_percent`, `mcp_active_threads`
- `mcp_plugin_status` - 1 for each loaded plugin
- `mcp_build_info` - its `version` label is the package version

**STDIO server**
- `mcp_tool_calls_total` - Tool calls by tool and status

**Both, once the event occurs**
- `mcp_dispatcher_symbol_lookup_duration_seconds`,
  `mcp_dispatcher_search_duration_seconds`,
  `mcp_dispatcher_fallback_duration_seconds`
- `mcp_errors_by_type_total` - Handled errors by module and exception
- `mcp_storage_readonly_total` - Stores that became read-only after a disk failure
- `mcp_watcher_sweep_errors_total`
- `mcp_artifact_errors_by_class_total`, `mcp_rate_limit_sleeps_total`

## Metrics without values

The server defines these metrics but does not fill them. Do not build alerts on them:

- `mcp_requests_total`, `mcp_request_duration_seconds`
- `mcp_plugin_load_duration_seconds`, `mcp_plugin_errors_total`
- `mcp_symbols_indexed_total`, `mcp_files_indexed_total`, `mcp_indexing_duration_seconds`
- `mcp_search_requests_total`, `mcp_search_duration_seconds`, `mcp_search_results_count`
- `mcp_cache_hits_total`, `mcp_cache_misses_total`, `mcp_cache_evictions_total`
- `mcp_database_queries_total`, `mcp_database_query_duration_seconds`,
  `mcp_database_connections`
- `mcp_files_watched`, `mcp_file_changes_total`, `mcp_errors_total`

## Prometheus

The scrape job needs an admin token. Tokens expire after `ACCESS_TOKEN_EXPIRE_MINUTES`
(default 30), so renew the file before that:

```yaml
scrape_configs:
  - job_name: 'mcp_server'
    authorization:
      credentials_file: /etc/prometheus/mcp-token
    static_configs:
      - targets: ['mcp-server:8000']
```

## Sample files

- `monitoring/grafana/dashboards/mcp-server-dashboard.json` - only the memory panel gets data
- `monitoring/prometheus/alerts.yml` - only `HighMemoryUsage` and `MCPServerDown` can work as
  intended. `FileWatcherStopped` always fires, because `mcp_files_watched` stays 0.
  `MCPServerDown` and `FileWatcherStopped` need the job name `mcp_server`;
  `monitoring/config/prometheus.yml` uses `mcp-server` and loads no rule file
- `docker-compose.yml`, services `prometheus` and `grafana` (profile `monitoring`) - the
  Prometheus configuration sends no token, so the gateway refuses the scrape; the Grafana
  folders that it mounts are not in the repository, so import the dashboard by hand
- `docker/compose/production/docker-compose.monitoring.yml` - does not start as shipped:
  the files that it mounts are not beside it, and it needs an existing Docker network
  `mcp_network`. It also needs `GRAFANA_ADMIN_PASSWORD`; see
  [ports and passwords](../docker/README.md#ports-and-passwords)
