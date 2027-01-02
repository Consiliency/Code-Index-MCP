# Dart Plugin Agent Configuration

The plugin is `Plugin` in `plugin.py`. The declarations come from the Tree-sitter grammar for Dart (`declarations.py`); hover texts, references and completions use text search. It implements `IPlugin` (`mcp_server/plugin_base.py`), and `IDartPlugin` and `ILanguageAnalyzer` (`mcp_server/interfaces/plugin_interfaces.py`).

## Commands
- **Install**: `uv sync --locked --extra dev`
- **Test**: `uv run pytest tests/test_dart_plugin.py -v --no-cov` (without `--no-cov`, the 35% coverage gate in `pytest.ini` applies to this one file)
- **Lint**: `make agent-lint-local` (black, isort, flake8, new mypy findings; whole project)

## Behavior
- **Files**: `.dart`, lower case only.
- **Symbol kinds**: `class`, `abstract_class`, `widget`, `state`, `enum`, `mixin`, `extension`, `extension_type`, `typedef`, `function`, `local_function`, `method`, `build_method`, `lifecycle_method`, `getter`, `setter`, `operator`, `constructor`, `property`, `variable`, `constant`.
- **Names**: a member is `Type.member`, a function inside another one `outermost.inner`, the unnamed constructor of `A` is `A.A`. The part after the last dot is found too. Members of an extension without a name have only their own name.
- **Widgets**: a class is a `widget` if the type after `extends` ends with `Widget`, and a `state` if it is `State`. `pubspec.yaml` is not consulted.
- **Not extracted**: enum constants, local variables, extensions without a name, the field of an extension type, and the constructor and fields in a Dart 3.13 class header.
- **Dart 3.13 headers**: the grammar knows neither `class A extends B;` nor `class const A(final int x) {}`. `_with_older_headers` rewrites them on the same lines before parsing.
- **Grammar**: `dart` is one of the required grammars (`mcp-index grammars prefetch`). Without it a build leaves the Dart files out and says so in the coverage.
- **Lines**: a symbol starts at the line of its name and ends with its declaration.
- **Imports and exports**: returned in the shard as `imports` and `exports`, not stored.
- **References**: `findReferences` matches whole words in the files this instance has indexed. If it has indexed none, it scans the current directory.
- `IPlugin` methods return plain values. The `IDartPlugin` and `ILanguageAnalyzer` methods return `Result`.
- The constructor reads the matching files under the current directory (except build folders) into its search index, unless `MCP_SKIP_PLUGIN_PREINDEX=true`. The sandbox worker sets that.
- With `SEMANTIC_SEARCH_ENABLED=true` and the plugin sandbox disabled (`MCP_PLUGIN_SANDBOX_DISABLE=1`), the package loads `plugin_semantic.py` instead. It uses the same declarations.
