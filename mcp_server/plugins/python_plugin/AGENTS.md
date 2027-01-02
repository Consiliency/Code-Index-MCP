# Python Plugin Agent Configuration

## Implementation Status
Implemented. Support tier: see `docs/SUPPORT_MATRIX.md`.

## Overview
The Python plugin uses Tree-sitter for parsing and Jedi for lookups without a SQLite store.

## Actual Implementation

### What It Does
- **Parsing**: Uses Tree-sitter to parse Python files
- **Indexing**: Both `Plugin` and `PythonPluginSemantic` statically extract top-level functions/classes and immediate class methods, including decorated and async declarations. Locations start at the declaration, with existing signature formats preserved.
- **Symbol Lookup**: `Plugin` reads the SQLite store when it has one, without a fallback to the files. Without a store, and in `PythonPluginSemantic`, Jedi searches the files.
- **Chunk Storage**: With a store, saves the chunks from `treesitter-chunker`
- **Reference Finding**: Not reliable. `findReferences` calls Jedi's `get_references()` without a position, so Jedi only looks at the name at the very end of each file.
- **Search**: Fuzzy text search across all Python files
- **Pre-indexing**: Adds the text of all `.py` and `.pyw` files to the search index on startup, unless `MCP_SKIP_PLUGIN_PREINDEX=true`; `mcp-index serve` and the sandbox workers set it

### What It Does NOT Do
- Does NOT use Python's AST module
- Does NOT index variables or arbitrary nested functions/classes beyond immediate class methods
- Does NOT resolve imports
- Does NOT extract detailed type information
- Does NOT support semantic/embedding-based search (`PythonPluginSemantic` has a deprecated opt-in; the server does not use it)
- Does NOT cache parsed results
- Does NOT execute decorators, resolve decorator-generated symbols, or evaluate metaclasses

## ESSENTIAL_COMMANDS

```bash
# Test Python Plugin Directly
python -c "from mcp_server.plugins.python_plugin.plugin import Plugin; p = Plugin(); print('Plugin loaded successfully')"

# Test Tree-sitter Python Parsing
python -c "from mcp_server.utils.treesitter_wrapper import TreeSitterWrapper; ts = TreeSitterWrapper(); print(ts.parse(b'def hello(): pass'))"

# Test via Gateway API (needs an access token with read permission)
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8765/symbol?symbol=parse"
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8765/search?q=def%20parse&limit=10"

# Test Jedi Integration
python -c "import jedi; script = jedi.Script(code='def test(): pass\ntest()', path='test.py'); print([d.name for d in script.get_names()])"

# Plugin Testing
uv run pytest tests/test_python_plugin.py -v --no-cov
```

## Files

- `plugin.py`: `Plugin`, the default
- `plugin_semantic.py`: `PythonPluginSemantic`, exported as `Plugin` by the package when `SEMANTIC_SEARCH_ENABLED=true`; the server always uses `plugin.py`

Both export the `IPlugin` methods `supports`, `indexFile`, `getDefinition`, `findReferences` and `search`.

## Code Structure

```python
class Plugin(IPlugin):
    lang = "python"

    def __init__(self, sqlite_store=None, preindex=True): ...
    def supports(self, path): ...            # .py and .pyw
    def indexFile(self, path, content): ...  # symbols with signatures like "def foo(...):"
    def getDefinition(self, symbol): ...     # "name" or, with a store, "Class.method"
    def findReferences(self, symbol): ...
    def search(self, query, opts=None): ...  # FuzzyIndexer; empty for semantic=True
```

## Limitations

1. **Limited Symbol Types**: Indexes top-level functions/classes and immediate methods, including decorated declarations; arbitrary nested definitions and runtime-generated symbols remain unsupported
2. **Simple Signatures**: `Plugin` extracts signatures without parameters; `PythonPluginSemantic` keeps them
3. **No Caching**: Jedi lookups re-parse the files on every call
4. **No Import Analysis**: Cannot resolve imports or dependencies
5. **Basic Error Handling**: Silently skips files with errors

## Dependencies
- `jedi`: For Python code intelligence
- `TreeSitterWrapper`: Internal utility for Tree-sitter parsing
- `FuzzyIndexer`: Internal utility for text search

## Testing
Test with `tests/test_python_plugin.py` to verify basic functionality.
