# add-feature

Add a new feature to Code-Index-MCP following the plugin-based architecture.

## Feature: $ARGUMENTS[0] (Type: $ARGUMENTS[1])

### 1. **Planning Phase**
- Define feature scope and requirements
- Determine if it's a new plugin, core feature, or utility
- Identify dependencies (Tree-sitter grammars, external libraries)
- Plan integration with existing components

### 2. **Architecture Design**

#### For New Language Plugin:
```
mcp_server/
├── plugins/
│   └── $ARGUMENTS[0]_plugin/
│       ├── __init__.py        # from .plugin import Plugin
│       ├── plugin.py           # Implements IPlugin interface
│       ├── AGENTS.md          # AI agent configuration
│       └── CLAUDE.md          # Points to AGENTS.md for instructions
```

#### For Core Feature:
```
mcp_server/
├── $ARGUMENTS[0].py           # Core implementation
├── utils/
│   └── $ARGUMENTS[0]_helper.py # Supporting utilities
tests/
└── test_$ARGUMENTS[0].py      # Unit tests
```

### 3. **Plugin Implementation Template**
```python
# mcp_server/plugins/$ARGUMENTS[0]_plugin/plugin.py
from pathlib import Path
from typing import Iterable

from ...plugin_base import (
    IPlugin, IndexShard, SymbolDef, 
    Reference, SearchResult, SearchOpts
)
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

class Plugin(IPlugin):
    lang = "$ARGUMENTS[0]"
    
    def __init__(self) -> None:
        self._parser = Parser(get_language("$ARGUMENTS[0]"))
        # Initialize language-specific components
    
    def supports(self, path: str | Path) -> bool:
        """Check if file extension matches plugin."""
        return Path(path).suffix in {".ext", ".extension"}
    
    def indexFile(self, path: str | Path, content: str) -> IndexShard:
        """Parse and index file content."""
        # Implementation using tree-sitter
        pass
    
    def getDefinition(self, symbol: str) -> SymbolDef | None:
        """Find symbol definition."""
        pass
    
    def findReferences(self, symbol: str) -> Iterable[Reference]:
        """Find all references to symbol."""
        pass
    
    def search(self, query: str, opts: SearchOpts | None = None) -> Iterable[SearchResult]:
        """Search for code patterns."""
        pass
```

### 4. **Registration**
```python
# mcp_server/plugins/plugin_factory.py, beside the other plugins
try:
    from .$ARGUMENTS[0]_plugin import Plugin as NewPlugin

    SPECIFIC_PLUGINS["$ARGUMENTS[0]"] = NewPlugin
except ImportError:
    logger.info("$ARGUMENTS[0] plugin not available, will use generic")

# New entry in SPECIFIC_PLUGIN_MODULES of the same file (sandboxed mode)
"$ARGUMENTS[0]": "mcp_server.plugins.$ARGUMENTS[0]_plugin",
```

### 5. **Tree-sitter Grammar Setup**
```python
# New entry in LANGUAGE_CONFIGS, mcp_server/plugins/language_registry.py
"$ARGUMENTS[0]": {
    "code": "$ARGUMENTS[0]",
    "name": "$ARGUMENTS[0]",
    "extensions": [".ext", ".extension"],
    # "grammar": "...",  # only if tree-sitter-language-pack uses another name
},
```

Grammars come from `tree-sitter-language-pack`. Download them with
`mcp-index grammars prefetch`.

### 6. **Architecture Documentation**
```plantuml
# Create architecture/level4/$ARGUMENTS[0]_plugin.puml
@startuml $ARGUMENTS[0]_plugin
!define COMPONENT_INTERFACE <<Component Interface>>

package "mcp_server.plugins.$ARGUMENTS[0]_plugin" <<Component>> {
    
    class Plugin implements IPlugin {
        +lang: str = "$ARGUMENTS[0]"
        -_parser: Parser
        
        +supports(path: str | Path): bool
        +indexFile(path: str | Path, content: str): IndexShard
        +getDefinition(symbol: str): SymbolDef | None
        +findReferences(symbol: str): Iterable[Reference]
        +search(query: str, opts: SearchOpts | None): Iterable[SearchResult]
    }
}
@enduml
```

### 7. **Update Architecture DSL**
```dsl
# In architecture/workspace.dsl, inside the pluginFramework container
$ARGUMENTS[0]Plugin = component "$ARGUMENTS[0] Plugin" "$ARGUMENTS[0] code analysis" "Python Class" {
    tags "Language Plugin"
}
```

### 8. **Testing Implementation**
```python
# tests/test_$ARGUMENTS[0]_plugin.py
import pytest
from mcp_server.plugins.$ARGUMENTS[0]_plugin.plugin import Plugin

def test_plugin_initialization():
    plugin = Plugin()
    assert plugin.lang == "$ARGUMENTS[0]"

def test_supports_correct_extensions():
    plugin = Plugin()
    assert plugin.supports("test.ext")
    assert not plugin.supports("test.py")

def test_index_file():
    plugin = Plugin()
    shard = plugin.indexFile("test.ext", "content")
    assert shard["language"] == "$ARGUMENTS[0]"
```

### 9. **Documentation Files**

#### AGENTS.md Template:
```markdown
# $ARGUMENTS[0] Plugin Agent Configuration

## Status: ⚠️ In Development

You are working with the $ARGUMENTS[0] plugin for the MCP code indexer.

## Capabilities
- Parse $ARGUMENTS[0] source files
- Extract symbols and definitions
- Find references across codebase
- Support semantic search

## Current Implementation
- [ ] Tree-sitter grammar integration
- [ ] Symbol extraction
- [ ] Reference tracking
- [ ] Search functionality

## Usage
The plugin automatically handles files with extensions: .ext, .extension
```

#### CLAUDE.md Template:
```markdown
# Claude Agent Instructions

> **AI Agents:** Do not modify this file directly. Add any updates to `AGENTS.md` in this directory.

This file intentionally mirrors `AGENTS.md`.
Please read `AGENTS.md` in this directory for full details.
```

### 10. **Implementation Checklist**
- [ ] Create plugin directory structure
- [ ] Implement IPlugin interface
- [ ] Add tree-sitter grammar if needed
- [ ] Register the plugin in plugin_factory.py and language_registry.py
- [ ] Create test file
- [ ] Add AGENTS.md configuration
- [ ] Add CLAUDE.md reference pointing to AGENTS.md
- [ ] Update architecture diagrams
- [ ] Update architecture/workspace.dsl
- [ ] Test with sample files
- [ ] Update main documentation
- [ ] Add the language to docs/SUPPORT_MATRIX.md

### 11. **Core Feature Alternative**

If implementing a core feature instead of a plugin:

```python
# mcp_server/$ARGUMENTS[0].py
class $ARGUMENTS[0]:
    """Core feature implementation."""
    
    def __init__(self, config: dict):
        self.config = config
    
    # Feature-specific methods
```

Update gateway or dispatcher to integrate:
```python
# mcp_server/gateway.py
from mcp_server.$ARGUMENTS[0] import $ARGUMENTS[0]

# Initialize and use feature
feature = $ARGUMENTS[0](config)
```

### 12. **Current Project Structure Reference**
```
Code-Index-MCP/
├── mcp_server/
│   ├── plugins/
│   │   ├── <language>_plugin/
│   │   ├── generic_treesitter_plugin.py
│   │   ├── language_registry.py
│   │   └── plugin_factory.py
│   ├── cli/          (commands and the stdio MCP server)
│   ├── dispatcher/
│   ├── storage/
│   ├── utils/
│   ├── watcher/
│   ├── gateway.py    (HTTP server)
│   └── plugin_base.py
├── architecture/
│   ├── level4/ (PlantUML diagrams)
│   └── workspace.dsl (Structurizr)
├── docs/
├── ai_docs/
└── tests/
```

### Notes:
- A language without its own plugin uses the generic tree-sitter plugin. Its entry in `language_registry.py` is enough.