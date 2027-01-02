# C++ Plugin Agent Configuration

The plugin is `Plugin` in `plugin.py`. It parses C++ with the `cpp` grammar from `tree-sitter-language-pack`. It implements `IPlugin` (`mcp_server/plugin_base.py`), and `ICppPlugin` and `ILanguageAnalyzer` (`mcp_server/interfaces/plugin_interfaces.py`).

## Commands
- **Install**: `uv sync --locked --extra dev`
- **Grammars**: `uv run mcp-index grammars prefetch` caches them; otherwise they are downloaded on first use.
- **Test**: `uv run pytest tests/test_cpp_plugin.py -v --no-cov` (without `--no-cov`, the 35% coverage gate in `pytest.ini` applies to this one file)
- **Lint**: `make agent-lint-local` (black, isort, flake8, new mypy findings; whole project)

## Behavior
- **Files**: `.cpp`, `.cc`, `.cxx`, `.c++`, `.hpp`, `.h`, `.hh`, `.h++`, `.hxx`, in any letter case. The server sends `.h` files to the C plugin, because C owns `.h` in `language_registry.py`. That plugin takes the names of C++ headers from `declarations.py` too.
- **Symbol kinds**: `namespace`, `class`, `struct`, `union`, `function`, `method`, `constructor`, `destructor`, `field`, `enum`, `enumerator`, `typedef`, `type_alias`, `concept`.
- **Names** (`declarations.py`): qualified with namespace and class (`outer::inner::MyClass`), except namespaces themselves. An unnamed namespace, `extern "C"` and `#if` add nothing to the name. A method defined outside its class is `Foo::bar` with the kind `method`; it is a `function` if `Foo` is a namespace that the same file opens.
- **Secondary symbols**: declarations without a body, aliases of a type with the same name, constructors, fields and enumerators have `"secondary": true` in their metadata. `symbol_lookup` prefers other symbols of the same name.
- **Macros**: words in capitals that the grammar would take for a name or a type (`class FOO_API Foo`, `FOO_NAMESPACE_BEGIN`, `f() const FOO_LOCKS(mu) {`) are blanked before parsing. Positions stay.
- **Templates**: keep the kind of the class or function and set `is_template`. `parse_templates` returns them with type `template`.
- **Base classes**: plain and qualified names appear in the class signature. Template bases (`Base<T>`), access levels and `virtual` are left out.
- **Not extracted**: lambdas, macros, variables outside classes, anything inside a function body, and what the grammar cannot parse, for example a class with an `#if` in the middle of an expression.
- **References**: `findReferences` matches whole words, line by line, in the files this instance has indexed. If it has indexed none, it scans the current directory.
- `search` returns nothing for `semantic` requests.
- `IPlugin` methods return plain values. The `ICppPlugin` and `ILanguageAnalyzer` methods return `Result`.
- The constructor reads the matching files under the current directory (except build folders) into its search index, unless `MCP_SKIP_PLUGIN_PREINDEX=true`. The sandbox worker sets that.
- The server always uses `plugin.py`. The package exports the simpler `plugin_semantic.py` as `Plugin` when `SEMANTIC_SEARCH_ENABLED=true`.
