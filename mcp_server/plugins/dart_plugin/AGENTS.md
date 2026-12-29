# Dart Plugin Agent Configuration

The plugin is `Plugin` in `plugin.py`. It uses regular expressions, not Tree-sitter. It implements `IPlugin` (`mcp_server/plugin_base.py`), and `IDartPlugin` and `ILanguageAnalyzer` (`mcp_server/interfaces/plugin_interfaces.py`).

## Commands
- **Install**: `uv sync --locked --extra dev`
- **Test**: `uv run pytest tests/test_dart_plugin.py -v --no-cov` (without `--no-cov`, the 35% coverage gate in `pytest.ini` applies to this one file)
- **Lint**: `make agent-lint-local` (black, isort, flake8, new mypy findings; whole project)

## Behavior
- **Files**: `.dart`, lower case only.
- **Symbol kinds**: `class`, `abstract_class`, `widget`, `state`, `method`, `build_method`, `lifecycle_method`, `property`, `enum`, `mixin`, `extension`, `function`, `main_function`, `private_function`, `variable`, `constant`, `typedef`.
- **Widgets**: a class is a `widget` if the type after `extends` contains `Widget`, so `State<MyWidget>` counts as one too. `pubspec.yaml` is not consulted.
- **Not extracted**: methods written with a return type (including `Widget build(...)`), constructors, fields with a nullable type or `late`, `sync*` and `async*` functions, top-level variables without `const`, `final` or `var`, and classes with modifiers other than `abstract`.
- **Lines**: a symbol's span covers only the line where it starts.
- **Imports and exports**: returned in the shard as `imports` and `exports`, not stored.
- **References**: `findReferences` matches whole words in the files this instance has indexed. If it has indexed none, it scans the current directory.
- `IPlugin` methods return plain values. The `IDartPlugin` and `ILanguageAnalyzer` methods return `Result`.
- The constructor reads the matching files under the current directory (except build folders) into its search index, unless `MCP_SKIP_PLUGIN_PREINDEX=true`. The sandbox worker sets that.
- With `SEMANTIC_SEARCH_ENABLED=true` and the plugin sandbox disabled (`MCP_PLUGIN_SANDBOX_DISABLE=1`), the package loads `plugin_semantic.py` instead. Its symbol extraction is a simple line scan, not the one described here.
