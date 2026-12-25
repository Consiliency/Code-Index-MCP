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

**Solution**:
- Windows: Install Visual Studio Build Tools
- Linux: `sudo apt-get install build-essential`
- Mac: `xcode-select --install`

### Windows Path-Length Fallback
**Problem**: Windows tools still report long-path failures after cloning the repo.

**Solution**:
- Keep the checkout on the cleaned source tree; tracked files are held to the 160-character tracked-path limit and the release audit checks wheel member depth separately.
- Prefer a short local clone path first.
- If your machine or a third-party tool still hits Windows path limits, use `git config --global core.longpaths true` as a fallback after the repo tree is clean.

## Server Startup Problems

### Port Already in Use
**Problem**: `ERROR: [Errno 48] Address already in use`

**Solution**:
```bash
# Find process using the default port 8765
lsof -i :8765  # Linux/Mac
netstat -ano | findstr :8765  # Windows

# Kill the process or use different port
mcp-index serve --port 9123
```

### Import Errors
**Problem**: `ImportError: cannot import name 'app' from 'mcp_server.gateway'`

**Solution**:
```bash
# Ensure you're in project root
pwd  # Should show /path/to/Code-Index-MCP

# Add project to Python path
export PYTHONPATH="${PYTHONPATH}:$(pwd)"
```

## Plugin Errors

### Plugin Not Found
**Problem**: `Plugin 'python' not found`

**Solution**:
1. Check plugin is listed in `SPECIFIC_PLUGINS` in `mcp_server/plugins/plugin_factory.py`
2. Verify plugin file exists in correct location
3. Check for import errors in plugin

### Tree-sitter Language Not Installed
**Problem**: `Language 'python' not available`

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
**Problem**: `{"detail": "Invalid file path"}`

**Solution**: Ensure file paths are absolute and within project directory

### 404 Not Found
**Problem**: `{"detail": "Symbol not found"}`

**Solution**: 
- Verify file has been indexed
- Check symbol name spelling
- Ensure correct file extension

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
# Start the admin gateway with verbose server logs
uvicorn mcp_server.gateway:app --reload --log-level debug
```

## Getting Help

If you're still having issues:

1. **Check existing issues**: [GitHub Issues](https://github.com/Consiliency/Code-Index-MCP/issues)
2. **Ask in discussions**: [GitHub Discussions](https://github.com/Consiliency/Code-Index-MCP/discussions)
3. **Create a bug report** with:
   - Error message and stack trace
   - Steps to reproduce
   - System information (OS, Python version)
   - Relevant configuration

## Common Error Messages

| Error | Likely Cause | Solution |
|-------|--------------|----------|
| `ConnectionRefusedError` | Server not running | Start server with `mcp-index serve` |
| `JSONDecodeError` | Invalid request body | Check API request format |
| `TimeoutError` | Large file or slow system | Increase timeout settings |
| `MemoryError` | Out of RAM | Lower `MCP_MAX_MEMORY_MB` or file limits |
