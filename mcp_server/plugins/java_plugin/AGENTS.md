# Java Plugin Agent Instructions

## Overview
This plugin provides comprehensive Java language support for the MCP code indexing system, including advanced features for Java-specific constructs.

## Features

### 1. Import Resolution
- Records the imports of each file, with static and wildcard flags
- `import_resolver.resolve_import()` finds the file of a class in the project; for a
  nested class, the file that contains it. If main and test code have a file for the
  same class, the main file is used.
- A wildcard import of a package in the project resolves to its folder. Imports from
  the JDK or from dependencies resolve to `None`.

### 2. Type Analysis
- Tracks class inheritance and interface implementation
- Records type parameters and their bounds
- Access modifier analysis (public, private, protected, package-private)
- Static, final, and abstract modifier tracking

### 3. Build System Integration
- **Maven Support**:
  - Parses `pom.xml` files
  - Extracts dependencies; versions from `<dependencyManagement>` are not
    applied, and a missing version becomes `latest`
  - Replaces a `${name}` version from `<properties>`
  - Reads the `pom.xml` files in the root and its direct subdirectories
- **Gradle Support**:
  - Parses `build.gradle` and `build.gradle.kts`
  - Extracts dependencies from various DSL formats
  - Detects Android projects
  - Handles Kotlin DSL syntax

### 4. Cross-File Reference Tracking
- Tracks method calls across files
- Monitors class inheritance relationships
- Interface implementation tracking
- Call graph generation
- Impact analysis (`analyze_impact`): the files that use a file, the files that use
  those (one level further and no more), and the direct users with `test` in their path

## Usage

### Basic Usage
```python
from mcp_server.plugins.java_plugin import Plugin
from mcp_server.storage.sqlite_store import SQLiteStore

# Create plugin
plugin = Plugin(sqlite_store=SQLiteStore("index.db"))

# Index a file
plugin.indexFile("src/main/java/Example.java", content)

# getDefinition() and findReferences() return nothing at present.
# Users of a class: symbol, and the file that defines it as given to indexFile
references = plugin.cross_file_analyzer.find_all_references("MyClass", "src/main/java/Example.java")
```

### Advanced Features

#### Import Analysis
```python
# Get import information for a file (the same path as given to indexFile)
imports = plugin.analyze_imports(Path("src/main/java/Example.java"))
```

#### Type Analysis
```python
# The analyzer is created on first use and knows only files indexed after that
plugin.type_analyzer
plugin.indexFile("src/main/java/Example.java", content)

# Get type information
type_info = plugin.type_analyzer.get_type_info("MyClass", "Example.java")

# Find all implementations of an interface: (class name, "unknown") pairs
implementations = plugin.type_analyzer.find_implementations("MyInterface")

# Check inheritance
is_subtype = plugin.type_analyzer.is_subtype_of("MyClass", "MyInterface")
```

#### Build System
```python
# Get project dependencies
dependencies = plugin.get_project_dependencies()

# Get project structure
structure = plugin.build_system.get_project_structure()
```

#### Cross-File Analysis
```python
# Get class hierarchy (from the type analyzer, see above)
hierarchy = plugin.get_class_hierarchy("MyClass")

# Get package structure
packages = plugin.get_package_structure()

# Analyze impact of changes (the same path as given to indexFile)
impact = plugin.cross_file_analyzer.analyze_impact("src/main/java/Example.java")
```

## Implementation Details

### File Structure Detection
When created, the plugin indexes every `.java` file under the current directory,
except in `target`, `build`, `.gradle`, `out`, `bin`, `.idea` and `.settings`.
`MCP_SKIP_PLUGIN_PREINDEX=true` turns this off; the sandbox worker sets it.

### Symbol Extraction
Extracts the following Java constructs:
- Classes, interfaces, enums, records and annotation types
- Methods, including the elements of annotation types
- Constructors (`symbol_lookup` prefers the type of the same name)
- Fields, including the constants of interfaces

`symbol` is the simple name; `qualified_name` adds the package and the outer types. It is
`None` inside a method, an anonymous class or the body of an enum constant.
Enum constants, record components and modules are not extracted.

The symbols and imports come from the Tree-sitter grammar, which goes on after a syntax
error. There is no text search behind it. `javalang` serves only the import resolver, the
type analyzer and the cross-file analysis. It cannot parse a `module-info.java` (Java 9) or
newer syntax such as records, so they know less about such files.

### Type System
- Knows primitive types and common `java.lang` and `java.util` types by name
- Registers each declared type by its simple and its fully qualified name

### Performance Considerations
- Lazy loading of analyzers to reduce memory usage
- Cross-file references are cached per symbol and not refreshed after a change
- `getDefinition` compares a name that the chunker does not supply, so it returns `None`
  at present; `findReferences` needs a definition and so returns nothing

## Dependencies
- `javalang`: For import resolution, type and cross-file analysis. It is optional: install it with
  `uv sync --locked --extra dev --extra java` (name every extra you use: `uv sync` removes the others).
  Without it the plugin state is `missing_extra`.
- Standard library: `xml.etree` for Maven POM parsing
- `re`: For Gradle build file parsing

## Limitations
- Gradle parsing uses regex patterns (full Groovy/Kotlin parsing would require additional dependencies)
- External dependency resolution is simplified (full resolution would require Maven/Gradle integration)
- Annotation processing is basic (no compile-time annotation processing)

## Future Enhancements
- Full Gradle build file parsing with Groovy/Kotlin AST
- Maven/Gradle plugin integration for accurate dependency resolution
- JavaDoc parsing and indexing
- Lombok support
- Spring Framework-specific features
- Android-specific constructs