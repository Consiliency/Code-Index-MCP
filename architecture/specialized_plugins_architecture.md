# Specialized Language Plugins Architecture

## Overview
This document covers seven language plugins that do more than read symbols from the syntax tree: they also look at imports, types and build files. Python, JavaScript, C, C++, Dart and HTML/CSS have their own plugins too, which are not described here. `docs/SUPPORT_MATRIX.md` says how well each language is supported.

## Base Classes

There is no single base class:

| Plugin | Base class |
|---|---|
| Java, Swift, Kotlin | `SpecializedPluginBase` (`mcp_server/plugins/specialized_plugin_base.py`), based on `GenericTreeSitterPlugin` |
| Rust | its own `SpecializedPluginBase` (`mcp_server/plugins/rust_plugin/plugin.py`), based on `GenericTreeSitterPlugin` |
| Go, C# | `PluginWithSemanticSearch` |
| TypeScript | `IPlugin` |

`SpecializedPluginBase` in `specialized_plugin_base.py` creates four parts when they are first used:

1. **Import resolver** (`IImportResolver`): imports and circular dependencies
2. **Type analyzer** (`ITypeAnalyzer`): types, generics and implementations
3. **Build system** (`IBuildSystemIntegration`): dependencies from build files
4. **Cross-file analyzer** (`ICrossFileAnalyzer`): references and call graph

`enable_semantic` is `False` by default, and plugin-level semantic search is deprecated. The dispatcher does semantic search for all languages.

## Components by Language

| Language | Folder in `mcp_server/plugins/` | Components |
|---|---|---|
| Java | `java_plugin` | `JavaImportResolver`, `JavaTypeAnalyzer`, `JavaBuildSystemIntegration` (Maven, Gradle), `JavaCrossFileAnalyzer` |
| Go | `go_plugin` | `GoModuleResolver` (`go.mod`), `GoPackageAnalyzer`, `GoInterfaceChecker` |
| Rust | `rust_plugin` | `RustModuleResolver`, `RustTraitAnalyzer` (traits, lifetimes), `CargoIntegration` |
| C# | `csharp_plugin` | `NamespaceResolver`, `TypeAnalyzer`, `NuGetIntegration` |
| Swift | `swift_plugin` | `SwiftModuleAnalyzer`, `SwiftProtocolChecker`, `ObjectiveCBridge` |
| Kotlin | `kotlin_plugin` | `NullSafetyAnalyzer`, `CoroutinesAnalyzer`, `JavaInteropAnalyzer` |
| TypeScript | `typescript_plugin` | `TypeAnnotationExtractor`, `TypeInferenceEngine`, `TSConfigParser`, `DeclarationHandler` (`.d.ts`) |

The Java plugin needs the `java` extra: `uv sync --locked --extra dev --extra java` (name every extra you use: `uv sync` removes the others). Without it the plugin state is `missing_extra`.

## Integration

- All plugins implement `IPlugin`.
- The dispatcher stores their results in the same SQLite schema; see [data_model.md](data_model.md).
- By default each plugin runs in a separate process; see [security_model.md](security_model.md).

The document plugins are described in [document_processing_architecture.md](document_processing_architecture.md).
