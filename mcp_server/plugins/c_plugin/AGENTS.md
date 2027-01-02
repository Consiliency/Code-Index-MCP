# C Plugin Agent Configuration

The plugin is `Plugin` in `plugin.py`. It parses C with the `c` grammar from `tree-sitter-language-pack` and implements `IPlugin` (`mcp_server/plugin_base.py`).

## Commands
- **Install**: `uv sync --locked --extra dev`
- **Grammars**: `uv run mcp-index grammars prefetch` caches them; otherwise they are downloaded on first use.
- **Test**: `uv run pytest tests/test_c_plugin.py -v --no-cov` (without `--no-cov`, the 35% coverage gate in `pytest.ini` applies to this one file)
- **Lint**: `make agent-lint-local` (black, isort, flake8, new mypy findings; whole project)

## Behavior
- **Files**: `.c` and `.h`, in any letter case. C owns `.h` in `language_registry.py`, so C++ headers named `.h` also come here.
- **Symbol kinds**: `function` (definitions only), `struct`, `enum`, `typedef`, `macro`, `variable` (outside functions).
- **Not extracted**: function prototypes, unions (a `typedef` of a union is), conditional compilation.
- **Includes**: `_extract_includes` finds them, but they are neither returned nor stored: `SQLiteStore` has no `store_import`.
- **References**: `findReferences` matches identifiers by name in the files this instance has indexed. If it has indexed none, it scans the current directory.
- `search` returns nothing for `semantic` requests.
- The constructor reads the matching files under the current directory (except build folders) into its search index, unless `MCP_SKIP_PLUGIN_PREINDEX=true`. The sandbox worker sets that.
- The server always uses `plugin.py`. The package exports the simpler `plugin_semantic.py` as `Plugin` when `SEMANTIC_SEARCH_ENABLED=true`.
