# Troubleshooting Guide

This guide helps you resolve common issues with Code-Index-MCP.

## Table of Contents
- [Installation Issues](#installation-issues)
- [Server Startup Problems](#server-startup-problems)
- [Plugin Errors](#plugin-errors)
- [Performance Issues](#performance-issues)
- [API Errors](#api-errors)
- [File System Issues](#file-system-issues)

## Installation Issues

### Python Version Mismatch
**Problem**: the installer reports that `index-it-mcp` requires Python `>=3.14`

**Solution**:
```bash
# Check Python version
python --version

# Let uv provide a 3.14 interpreter for the project environment
uv python install 3.14
uv sync --locked --python 3.14
```

### Missing Dependencies
**Problem**: `ModuleNotFoundError: No module named 'fastapi'`

**Solution**:
```bash
uv sync --locked
```

### Tree-sitter Build Errors
**Problem**: `error: Microsoft Visual C++ 14.0 is required`

**Solution**: Common platforms get prebuilt wheels. Only a platform without one needs a compiler:
- Windows: Install Visual Studio Build Tools
- Linux: `sudo apt-get install build-essential`
- Mac: `xcode-select --install`

### Windows Path-Length Fallback
**Problem**: Windows tools still report long-path failures after cloning the repo.

**Solution**:
- Keep the checkout on the cleaned source tree; tracked files are held to the 160-character tracked-path limit. `scripts/repo_clean_audit.py --wheel-depth` reports wheel member depth.
- Prefer a short local clone path first.
- If your machine or a third-party tool still hits Windows path limits, use `git config --global core.longpaths true` as a fallback after the repo tree is clean.

## Server Startup Problems

### Port Already in Use
**Problem**: `Address already in use`

**Solution**:
```bash
# Find process using the default port 8765
lsof -i :8765  # Linux/Mac
netstat -ano | findstr :8765  # Windows

# Kill the process or use different port
mcp-index serve --port 9123
```

### Import Errors
**Problem**: `ModuleNotFoundError: No module named 'mcp_server'`

**Solution**: From the project root, install the project into its environment:
```bash
uv sync --locked
```

## Plugin Errors

### Plugin Not Available
**Problem**: Files of one language are not indexed

**Solution**: Call the `list_plugins` MCP tool and read `state` and `remediation` in
`plugin_availability`:
- `missing_extra`: Java needs `uv sync --locked --extra java`; also name every other extra you use, because `uv sync` removes the others. The next `mcp-index repository sync` then indexes the files
- `unsupported`: the default plugin sandbox has no module for this language; see `docs/SUPPORT_MATRIX.md`

### Tree-sitter Language Not Installed
**Problem**: `grammar_unavailable`

**Solution**:
```bash
mcp-index grammars prefetch
```

## Performance Issues

### Slow Indexing
**Problem**: Indexing takes too long for large codebases

**Solutions**:
1. **Skip large files** (default limit 10 MiB):
   ```bash
   export MCP_MAX_FILE_SIZE_BYTES=5242880  # 5MB
   ```

2. **Exclude files**: add patterns to `.mcp-index-ignore`

3. **Use faster storage**: Move the repository to SSD

### High Memory Usage
**Problem**: Server using too much RAM

**Solutions**:
1. **Limit plugin memory** (default 1024 MB):
   ```bash
   export MCP_MAX_MEMORY_MB=512
   ```

2. **Limit the gateway cache** (default 100 MB):
   ```bash
   export CACHE_MAX_MEMORY_MB=50
   ```

## API Errors

### 400 Bad Request
**Problem**: `{"detail": {"code": "unsupported_search_mode"}}` or `unsupported_search_filters`

**Solution**: Use another search `mode`, or remove the filters

### 403 or 404 from `/reindex`
**Problem**: `path_outside_selected_repository` or `Path not found`

**Solution**: `path` must exist inside the selected repository. It may be relative to the repository root.

### Symbol Not Found
**Problem**: `GET /symbol` returns `null`

**Solution**:
- Verify file has been indexed
- Check symbol name spelling

### 503 Service Unavailable
**Problem**: `Index unavailable`

**Solution**: Run `mcp-index repository list -v` and follow the printed remediation

### 500 Internal Server Error
**Problem**: Server returns 500 error

**Solution**:
1. Check server logs for stack trace
2. Common causes:
   - Plugin crashes
   - Database locked
   - Out of memory

## File System Issues

### Permission Denied
**Problem**: `PermissionError: [Errno 13] Permission denied`

**Solution**:
```bash
# Check file permissions
ls -la problem_file.py

# Fix permissions
chmod 644 problem_file.py
```

### File Not Found
**Problem**: `FileNotFoundError: [Errno 2] No such file or directory`

**Solution**:
- Use absolute paths
- Check working directory
- Verify file exists: `ls -la /path/to/file`

### Symlink Issues
**Problem**: Symbolic links not followed

**Solution**: The indexer does not follow symbolic links. Register the real path instead.

## Debug Mode

```bash
# Start the admin gateway with uvicorn's debug logs; application logs stay at INFO.
# Needs JWT_SECRET_KEY and DEFAULT_ADMIN_PASSWORD.
uvicorn mcp_server.gateway:app --port 8765 --reload --log-level debug
```

## Getting Help

If you're still having issues:

1. **Check existing issues**: [GitHub Issues](https://github.com/Consiliency/Code-Index-MCP/issues)
2. **Create a bug report** with:
   - Error message and stack trace
   - Steps to reproduce
   - System information (OS, Python version)
   - Relevant configuration

## Common Error Messages

| Error | Likely Cause | Solution |
|-------|--------------|----------|
| `ConnectionRefusedError` | HTTP gateway not running | Start it with `mcp-index serve`. MCP clients use `mcp-index stdio` instead |
| HTTP 422 | Invalid request body or parameters | Check API request format |
| `MemoryError` | Out of RAM | Lower `MCP_MAX_MEMORY_MB` or file limits |
