# Go Plugin for MCP Server

The Go plugin provides comprehensive code analysis and indexing capabilities for Go programming language projects. It extends the base plugin functionality with Go-specific features like module resolution, package analysis, and interface satisfaction checking.

## Features

### 1. Module Resolution
- Parses `go.mod` files to understand module dependencies
- Resolves import paths to their actual locations
- Handles module replacements and local modules
- Distinguishes between standard library, external, and internal imports

### 2. Package Analysis
- Analyzes Go packages to extract type information
- Tracks package imports and dependencies
- Identifies exported symbols (types, functions, constants, variables); names in grouped `const (...)` and `var (...)` blocks are missed
- Maintains relationships between packages

### 3. Interface Satisfaction Checking
- Checks if types implement interfaces declared in the analyzed packages
- Tracks method implementations
- Identifies missing methods for interface compliance
- Supports embedded types and interfaces

### 4. Go Tools Integration
- `getDefinition` falls back to `go doc` for symbols not found in the local files (needs `go` on the `PATH`)

### 5. Cross-File Reference Tracking
- Finds references by a whole-word text search in all `.go` files under the current directory, including comments and strings

## Architecture

### Core Components

1. **GoModuleResolver** (`module_resolver.py`)
   - Parses and manages go.mod files
   - Resolves import paths
   - Tracks module dependencies and replacements

2. **GoPackageAnalyzer** (`package_analyzer.py`)
   - Analyzes package structure
   - Extracts type definitions, interfaces, and functions
   - Tracks package-level exports

3. **GoInterfaceChecker** (`interface_checker.py`)
   - Verifies interface implementations
   - Handles embedded types and method promotion
   - Generates interface implementation reports

4. **Plugin** (`plugin.py`)
   - Main plugin class inheriting from `PluginWithSemanticSearch`
   - Coordinates all Go-specific analysis
   - Provides API for code indexing and searching

## Usage

### Basic Initialization

```python
from mcp_server.plugins.go_plugin import Plugin as GoPlugin
from mcp_server.storage.sqlite_store import SQLiteStore

# Create plugin instance
sqlite_store = SQLiteStore("code_index.db")
go_plugin = GoPlugin(sqlite_store=sqlite_store)
```

### Indexing Go Files

```python
# Index a single file
with open("main.go", "r") as f:
    content = f.read()
    shard = go_plugin.indexFile("main.go", content)
    
# The shard contains extracted symbols
for symbol in shard['symbols']:
    print(f"{symbol['kind']}: {symbol['symbol']} at line {symbol['line']}")
```

### Module Information

```python
# Get current module information
module_info = go_plugin.get_module_info()
if module_info:
    print(f"Module: {module_info['name']}")
    print(f"Go version: {module_info['version']}")
    for dep in module_info['dependencies']:
        print(f"Dependency: {dep['module']} {dep['version']}")
```

### Package Analysis

```python
# Analyze a package
package_info = go_plugin.get_package_info("internal/handlers")
if package_info:
    print(f"Package: {package_info['name']}")
    print(f"Exports: {package_info['exports']}")
    print(f"Interfaces: {package_info['interfaces']}")
```

### Interface Checking

```python
# Check if a type implements an interface. Both must be declared in the analyzed
# packages; for others, such as http.Handler, the result is None.
result = go_plugin.check_interface_implementation("MyHandler", "Handler")
if result:
    print(f"Implements interface: {result['satisfied']}")
    if result['missing_methods']:
        print(f"Missing methods: {result['missing_methods']}")
```

### Symbol Search

```python
# Find symbol definition
definition = go_plugin.getDefinition("MyFunction")
if definition:
    print(f"Found at {definition['defined_in']}:{definition['line']}")
    print(f"Signature: {definition['signature']}")

# Find references
refs = go_plugin.findReferences("MyType")
for ref in refs:
    print(f"Referenced at {ref.file}:{ref.start_line}")

# Fuzzy search
results = go_plugin.search("Handler", {"limit": 10})
for result in results:
    print(f"{result['file']}:{result['line']} - {result['snippet']}")
```

## Go-Specific Symbol Types

The plugin indexes functions, methods, types and interfaces. A `const` or `var`
declaration gives at most one symbol, not one per name. The package analysis also
records struct fields, constants, variables and imports.

## Integration with Tree-Sitter

Symbols come from `treesitter-chunker` through `GenericTreeSitterPlugin`. A line-based
scan for `func` and `type` declarations adds names the chunker missed.

## Performance Considerations

- **Pre-indexing**: The plugin pre-indexes all Go files on initialization, unless `MCP_SKIP_PLUGIN_PREINDEX=true`; `mcp-index serve` and the sandbox workers set it
- **Caching**: Package analysis results are kept in memory, but the package is analyzed again for every file

## Limitations

1. **Build Tags**: Ignored
2. **Generated Code**: May not distinguish between generated and hand-written code
3. **Vendored Dependencies**: `vendor` directories are pre-indexed like project code
4. **CGO**: C code in CGO files is not analyzed

## Future Enhancements

- Integration with `gopls` language server for richer analysis
- Support for Go workspaces (go.work files)
- Advanced type inference and flow analysis
- Build tag awareness
- Test coverage integration