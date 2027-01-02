# JavaScript Plugin Agent Configuration

## ESSENTIAL_COMMANDS
- **Test**: `uv run pytest tests/test_js_plugin.py -v --no-cov`
- **Lint**: `make agent-lint-local` (whole project)

## Overview
- `plugin.py`: `Plugin`, the default. Parses with Tree-sitter grammars from `tree-sitter-language-pack`.
- `plugin_semantic.py`: `JsPluginSemantic`, exported as `Plugin` by the package when `SEMANTIC_SEARCH_ENABLED=true`; the server always uses `plugin.py`. It finds only functions, classes and `const` arrow functions, with line-based regular expressions.

## File Support
`Plugin` accepts `.js`, `.jsx`, `.mjs`, `.cjs`, `.ts`, `.tsx`, `.es6` and `.es`. Repository indexing never picks up `.es6` and `.es`, because the language registry does not list them. The server uses the separate `typescript_plugin` for `.ts` and `.tsx`.

## Symbols
- `indexFile` returns `file`, `symbols`, `language` (`js`) and `module_type` (`esm`, `commonjs` or `unknown`).
- Symbol kinds: `function`, `generator`, `arrow_function`, `variable`, `class`, `method`, `getter`, `setter`, `property`, `interface`, `type`.
- Class members are named `Class.member`.

## Behaviour
- `getDefinition` checks the files indexed so far, then parses the files under the current directory.
- `findReferences` is a whole-word text search.
- `search` uses `FuzzyIndexer` and returns nothing for `semantic=True`.
- On startup the plugin adds the text of the JavaScript and TypeScript files to the search index, unless `MCP_SKIP_PLUGIN_PREINDEX=true`; `mcp-index serve` and the sandbox workers set it. It skips `node_modules`, `dist`, `build`, `.next` and `*.min.*` files.

## Limitations
- React components are not told apart from other functions and classes.
- The constructor ignores `sqlite_store`. The server binds the plugin without a store and stores what `indexFile` returns. After a `bind(ctx)` with a store the plugin itself stores files, functions, classes and variables, without their scope; it does not store class members, imports or exports.
- No analysis of closures, promise chains or frameworks.
