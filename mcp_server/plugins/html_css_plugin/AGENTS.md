# HTML/CSS Plugin Agent Configuration

The plugin is `Plugin` in `plugin.py`. It uses one parser with the `html` grammar and one with the `css` grammar from `tree-sitter-language-pack`. It implements `IPlugin` (`mcp_server/plugin_base.py`), and `IHtmlCssPlugin` and `ILanguageAnalyzer` (`mcp_server/interfaces/plugin_interfaces.py`).

## Commands
- **Install**: `uv sync --locked --extra dev`
- **Grammars**: `uv run mcp-index grammars prefetch` caches them; otherwise they are downloaded on first use.
- **Test**: `uv run pytest tests/test_html_css_plugin.py -v --no-cov` (without `--no-cov`, the 35% coverage gate in `pytest.ini` applies to this one file)
- **Lint**: `make agent-lint-local` (black, isort, flake8, new mypy findings; whole project)

## Behavior
- **Files**: `.html`, `.htm`, `.xhtml`, `.css`, `.scss`, `.sass`, `.less`, in any letter case. In `language_registry.py`, `.scss` belongs to the generic `scss` language, and `.sass` and `.less` are not listed.
- **HTML symbol kinds**: `id` (`#main`), `class` (`.container`), `custom-element`, `data-attribute` (`[data-action]`).
- **CSS symbol kinds**: `id`, `class`, `pseudo-selector`, `attribute-selector`, `element-selector`, `keyframes`, `media-query`, `supports-rule`, `import-rule`, `charset-rule`, `namespace-rule`, `css-variable`.
- **Preprocessors**: SCSS, Sass and Less files are parsed with the CSS grammar. Their variables and mixins are not extracted.
- **Not extracted**: CSS inside `<style>` elements and `style` attributes.
- **References**: `findReferences` scans the HTML and CSS files under the current directory line by line. `get_cross_references` splits the result into `html_usage` and `css_definitions`.
- `search` returns nothing for `semantic` requests.
- `IPlugin` methods return plain values. The `IHtmlCssPlugin` and `ILanguageAnalyzer` methods return `Result`.
- The constructor reads the matching files under the current directory (except build folders) into its search index, unless `MCP_SKIP_PLUGIN_PREINDEX=true`. The sandbox worker sets that.
- With `SEMANTIC_SEARCH_ENABLED=true` and the plugin sandbox disabled (`MCP_PLUGIN_SANDBOX_DISABLE=1`), the package loads `plugin_semantic.py` instead. Its symbol extraction is a simple line scan, not the one described here, and it does not support `.xhtml`.
