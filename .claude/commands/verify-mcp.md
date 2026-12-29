# Verify MCP Usage

Check if MCP tools are being used correctly and efficiently.

## Usage
```
/verify-mcp
```

## What It Does

This command performs a self-check to verify:
1. MCP tools are available and working
2. Repository readiness is `ready`
3. Symbol lookup and code search return results
4. `index_unavailable` responses are treated as `native_search` fallback signals

## Verification Steps

1. **Check MCP Status**
   - Uses `mcp__code-index-mcp__get_status()`
   - Verifies index health and repository readiness

2. **Test Symbol Lookup**
   - Quick test: `mcp__code-index-mcp__symbol_lookup(symbol="PluginManager")`
   - Should return the definition

3. **Test Code Search**
   - Quick test: `mcp__code-index-mcp__search_code(query="def test_", limit=5)`
   - Should return up to 5 results

4. **List Available Plugins**
   - Uses `mcp__code-index-mcp__list_plugins()`
   - Should show the supported languages and the state of each plugin

## Expected Output

```
✅ MCP Verification Results:
- Status: Healthy
- Repository Readiness: ready
- Symbol Lookup: ok
- Code Search: ok
- Indexed Search: ready
- Fallback: index_unavailable -> safe_fallback native_search

All systems operational!
```

## Troubleshooting

If verification fails:
- Check if MCP server is running
- Verify index exists in .mcp-index/
- If readiness is non-ready, use native_search and run reindex when remediation asks for it
- Ensure AGENTS.md is loaded
- Review recent tool usage patterns

