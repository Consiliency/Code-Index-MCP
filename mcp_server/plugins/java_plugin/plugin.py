"""Java language plugin for comprehensive code analysis."""

from __future__ import annotations

import logging
from itertools import takewhile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import javalang
from chunker.parser import acquire_parser

from mcp_server.plugin_base import (
    IndexShard,
    Reference,
    SearchOpts,
    SearchResult,
    SymbolDef,
)
from mcp_server.plugins.specialized_plugin_base import (
    CrossFileReference,
    IBuildSystemIntegration,
    ICrossFileAnalyzer,
    IImportResolver,
    ImportInfo,
    ITypeAnalyzer,
    SpecializedPluginBase,
)
from mcp_server.storage.sqlite_store import SQLiteStore

from .build_system import JavaBuildSystemIntegration
from .import_resolver import JavaImportInfo, JavaImportResolver
from .type_analyzer import JavaTypeAnalyzer, JavaTypeInfo

logger = logging.getLogger(__name__)


#: The declarations that are symbols, with the kind to store.
_TYPE_KINDS = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "annotation_type_declaration": "annotation",
}
_MEMBER_KINDS = {
    "method_declaration": "method",
    "annotation_type_element_declaration": "method",
    "constructor_declaration": "constructor",
    "compact_constructor_declaration": "constructor",
    "field_declaration": "field",
    "constant_declaration": "field",  # In an interface.
}


#: Types and members in these have no qualified name in Java: they belong to an anonymous
#: class, to the body of an enum constant or to a method. Another declaration can have the
#: name that the enclosing type would give them.
_UNNAMED_SCOPES = {"object_creation_expression", "enum_constant", "block", "constructor_body"}


def _text(node: Any) -> str:
    return " ".join(node.text.decode("utf-8").split())


def _signatures(node: Any, declarators: List[Any]) -> List[str]:
    """One signature for each declarator: no annotations before it, no body, no value.

    Comments and annotations inside a parameter list stay.
    """
    left_out = {"variable_declarator", ",", ";", "line_comment", "block_comment", "ERROR"}
    body = node.child_by_field_name("body")
    parts = []
    for child in node.children:
        if child.type == "modifiers":
            parts += [_text(word) for word in child.children if not word.is_named]
        elif child.type not in left_out and child != body:
            parts.append(_text(child))
    shared = " ".join(parts).replace(" (", "(")
    if declarators == [node]:
        return [shared]
    return [
        f"{shared} " + "".join(map(_text, takewhile(lambda c: c.type != "=", field.children)))
        for field in declarators
    ]


def _declarations(content: str) -> Tuple[str, List[JavaImportInfo], List[Dict[str, Any]]]:
    """Package, imports and symbols of a Java file, in the order of the source.

    They come from the syntax tree, which knows current Java and goes on after an error
    (Consiliency/Code-Index-MCP#227). ``javalang`` knows neither records nor modules.
    """
    with acquire_parser("java") as parser:
        # The parser takes a NUL for the end of the file.
        root = parser.parse(content.replace("\0", " ").encode("utf-8")).root_node

    package = ""
    imports: List[JavaImportInfo] = []
    symbols: List[Dict[str, Any]] = []
    pending: List[Tuple[Any, Optional[str]]] = [(root, "")]
    while pending:
        node, owner = pending.pop()
        kind = _TYPE_KINDS.get(node.type) or _MEMBER_KINDS.get(node.type)
        if node.type in {"package_declaration", "import_declaration"}:
            named = {child.type: child for child in node.children}
            path = named.get("scoped_identifier") or named.get("identifier")
            if path is None:
                continue
            if node.type == "package_declaration":
                package = _text(path)
            else:
                imports.append(
                    JavaImportInfo(
                        module_path=_text(path),
                        is_static="static" in named,
                        is_wildcard="asterisk" in named,
                        line_number=node.start_point[0] + 1,
                    )
                )
            continue
        if kind:
            declarators = node.children_by_field_name("declarator") or [node]
            for declarator, signature in zip(declarators, _signatures(node, declarators)):
                found = declarator.child_by_field_name("name")
                if found is None or not found.text:
                    continue
                if (
                    node.type in _TYPE_KINDS
                    and any(child.is_error for child in node.children)
                    and (before := found.prev_sibling) is not None
                    and before.end_point[0] < found.start_point[0]
                ):
                    # ``class``, new line, ``void foo() {}``: the parser takes ``void`` for
                    # the missing name.
                    continue
                name = found.text.decode("utf-8")
                line, end_line = found.start_point[0] + 1, declarator.end_point[0] + 1
                qualified_name = None
                if owner is not None:
                    qualified_name = ".".join(filter(None, (owner or package, name)))
                symbols.append(
                    {
                        "symbol": name,
                        "qualified_name": qualified_name,
                        "kind": kind,
                        "language": "java",
                        "signature": signature,
                        "line": line,
                        "span": (line, end_line),
                    }
                )
                if node.type in _TYPE_KINDS:
                    owner = qualified_name
        if node.type in _UNNAMED_SCOPES:
            owner = None
        pending.extend((child, owner) for child in reversed(node.children))
    return package, imports, symbols


class JavaCrossFileAnalyzer(ICrossFileAnalyzer):
    """Cross-file reference analyzer for Java."""

    def __init__(self, plugin: "Plugin"):
        self.plugin = plugin
        self.reference_cache: Dict[str, List[CrossFileReference]] = {}

    def find_all_references(self, symbol: str, definition_file: str) -> List[CrossFileReference]:
        """Find all references to a symbol across files."""
        if symbol in self.reference_cache:
            return self.reference_cache[symbol]

        references = []

        # Search in all indexed files
        for file_path, symbols in self.plugin._file_symbols.items():
            if file_path == definition_file:
                continue

            try:
                content = Path(file_path).read_text(encoding="utf-8")

                # Parse the file
                tree = javalang.parse.parse(content)

                # Find method calls
                for _, node in tree.filter(javalang.tree.MethodInvocation):
                    if node.member == symbol:
                        line_no = self._get_line_number(content, node.position)
                        references.append(
                            CrossFileReference(
                                symbol=symbol,
                                source_file=file_path,
                                target_file=definition_file,
                                line_number=line_no,
                                reference_type="call",
                            )
                        )

                # Find type references
                for _, node in tree.filter(javalang.tree.ReferenceType):
                    if node.name == symbol:
                        line_no = self._get_line_number(content, node.position)
                        references.append(
                            CrossFileReference(
                                symbol=symbol,
                                source_file=file_path,
                                target_file=definition_file,
                                line_number=line_no,
                                reference_type="type",
                            )
                        )

                # Find inheritance
                for _, node in tree.filter(javalang.tree.ClassDeclaration):
                    if node.extends and node.extends.name == symbol:
                        line_no = self._get_line_number(content, node.position)
                        references.append(
                            CrossFileReference(
                                symbol=symbol,
                                source_file=file_path,
                                target_file=definition_file,
                                line_number=line_no,
                                reference_type="inherit",
                            )
                        )

                    if node.implements:
                        for impl in node.implements:
                            if impl.name == symbol:
                                line_no = self._get_line_number(content, node.position)
                                references.append(
                                    CrossFileReference(
                                        symbol=symbol,
                                        source_file=file_path,
                                        target_file=definition_file,
                                        line_number=line_no,
                                        reference_type="implement",
                                    )
                                )

            except Exception as e:
                logger.warning(f"Failed to analyze references in {file_path}: {e}")

        self.reference_cache[symbol] = references
        return references

    def _get_line_number(self, content: str, position: tuple) -> int:
        """Convert javalang position to line number."""
        if not position:
            return 0
        return position[0] if isinstance(position, tuple) else 0

    def get_call_graph(self, function_name: str) -> Dict[str, Set[str]]:
        """Get the call graph for a function."""
        call_graph = {}
        visited = set()  # Track visited functions to prevent infinite recursion

        def _build_graph(func_name: str):
            if func_name in visited:
                return
            visited.add(func_name)

            # Find all calls from this function
            definition = self.plugin.getDefinition(func_name)
            if not definition:
                return

            file_path = definition.get("defined_in")
            if not file_path:
                return

            try:
                content = Path(file_path).read_text(encoding="utf-8")
                tree = javalang.parse.parse(content)

                # Find the method declaration
                for _, method in tree.filter(javalang.tree.MethodDeclaration):
                    if method.name == func_name:
                        calls = set()

                        # Find all method calls within this method
                        for _, call in method.filter(javalang.tree.MethodInvocation):
                            calls.add(call.member)

                        call_graph[func_name] = calls

                        # Recursively build graph
                        for called_func in calls:
                            if called_func not in visited:
                                _build_graph(called_func)

            except Exception as e:
                logger.warning(f"Failed to build call graph for {func_name}: {e}")

        _build_graph(function_name)
        return call_graph

    def _referencing_files(self, file_path: str) -> List[str]:
        """Return the other files that use a symbol of this one, once per reference."""
        return [
            ref.source_file
            for symbol in self.plugin._file_symbols.get(file_path, [])
            for ref in self.find_all_references(symbol["symbol"], file_path)
            if ref.source_file != file_path
        ]

    def analyze_impact(self, file_path: str) -> Dict[str, List[str]]:
        """Analyze impact of changes to a file.

        ``transitive_dependents`` holds the dependents of the direct dependents, one level
        further and no more, so files that use each other are no problem.
        """
        direct = set(self._referencing_files(file_path))
        transitive = {
            name for direct_file in direct for name in self._referencing_files(direct_file)
        }
        return {
            "direct_dependents": list(direct),
            "transitive_dependents": list(transitive - direct - {file_path}),
            "affected_tests": [name for name in direct if "test" in name.lower()],
        }


class Plugin(SpecializedPluginBase):
    """Java language plugin with full support for Java ecosystem."""

    def __init__(
        self, sqlite_store: Optional[SQLiteStore] = None, enable_semantic: bool = False
    ) -> None:
        # Java language configuration
        language_config = {
            "code": "java",
            "name": "Java",
            "extensions": [".java"],
            "symbols": [
                "class_declaration",
                "interface_declaration",
                "enum_declaration",
                "method_declaration",
                "field_declaration",
                "constructor_declaration",
            ],
        }

        # Additional Java-specific state - initialize BEFORE calling super().__init__
        self._file_symbols: Dict[str, List[Dict]] = {}
        self._package_structure: Dict[str, Set[str]] = {}
        self._import_statements: Dict[str, List[JavaImportInfo]] = {}

        # Initialize base class. It pre-indexes the Java files unless
        # MCP_SKIP_PLUGIN_PREINDEX=true, and then resets the project context.
        super().__init__(language_config, sqlite_store, enable_semantic)
        self._project_root = Path.cwd()
        self._discover_build_files()

    def _create_import_resolver(self) -> IImportResolver:
        """Create Java import resolver."""
        return JavaImportResolver(self._project_root or Path.cwd())

    def _create_type_analyzer(self) -> ITypeAnalyzer:
        """Create Java type analyzer."""
        return JavaTypeAnalyzer(self._project_root or Path.cwd())

    def _create_build_system(self) -> IBuildSystemIntegration:
        """Create Java build system integration."""
        return JavaBuildSystemIntegration(self._project_root or Path.cwd())

    def _create_cross_file_analyzer(self) -> ICrossFileAnalyzer:
        """Create Java cross-file analyzer."""
        return JavaCrossFileAnalyzer(self)

    def _preindex(self) -> None:
        """Pre-index all Java files in the project."""
        self._project_root = Path.cwd()

        # Discover build files
        self._discover_build_files()

        # Index Java files
        for java_file in self._project_root.rglob("*.java"):
            try:
                if not self._should_index_file(java_file):
                    continue

                content = java_file.read_text(encoding="utf-8")
                self.indexFile(str(java_file), content)

            except Exception as e:
                logger.warning(f"Failed to pre-index {java_file}: {e}")

    def _should_index_file(self, file_path: Path) -> bool:
        """Check if file should be indexed."""
        # Skip common non-source directories
        skip_dirs = {"target", "build", ".gradle", "out", "bin", ".idea", ".settings"}

        for parent in file_path.parents:
            if parent.name in skip_dirs:
                return False

        return True

    def _discover_build_files(self):
        """Discover build files in the project."""
        self._build_files = []

        # Look for Maven POM
        pom = self._project_root / "pom.xml"
        if pom.exists():
            self._build_files.append(pom)

            # Also check for multi-module POMs
            for child_pom in self._project_root.glob("*/pom.xml"):
                self._build_files.append(child_pom)

        # Look for Gradle build files
        for gradle_file in ["build.gradle", "build.gradle.kts"]:
            build_file = self._project_root / gradle_file
            if build_file.exists():
                self._build_files.append(build_file)

                # Check for multi-module builds
                for child_build in self._project_root.glob(f"*/{gradle_file}"):
                    self._build_files.append(child_build)

        # Look for settings files
        for settings_file in ["settings.gradle", "settings.gradle.kts"]:
            if (self._project_root / settings_file).exists():
                self._build_files.append(self._project_root / settings_file)

    def supports(self, path: str | Path) -> bool:
        """Check if this plugin supports the given file."""
        path = Path(path)
        return path.suffix == ".java"

    def indexFile(self, path: str | Path, content: str) -> IndexShard:
        """Index a Java file."""
        path = str(path)

        # Index the text for search. Fails if the grammar of Java is missing.
        super().indexFile(path, content)

        package, imports, symbols = _declarations(content)
        self._import_statements[path] = imports
        # The analyzers exist only after their first use, and never during pre-indexing.
        if getattr(self, "_import_resolver", None):
            for import_info in imports:
                self.import_resolver.add_import(path, import_info)
        if getattr(self, "_type_analyzer", None):
            self.type_analyzer.analyze_file(path, content)

        # Store symbols for cross-reference
        self._file_symbols[path] = symbols

        # Update package structure
        if package:
            self._package_structure.setdefault(package, set()).add(path)

        return IndexShard(file=path, symbols=symbols, language="java")

    def getDefinition(self, symbol: str) -> Optional[SymbolDef]:
        """Get enhanced definition with Java-specific information."""
        definition = super().getDefinition(symbol)

        if definition:
            # Enhance with Java-specific info
            type_info = self.type_analyzer.get_type_info(symbol, definition.get("defined_in", ""))

            if type_info and isinstance(type_info, JavaTypeInfo):
                definition["java_info"] = {
                    "access": type_info.access_modifier,
                    "modifiers": {
                        "static": type_info.is_static,
                        "final": type_info.is_final,
                        "abstract": type_info.is_abstract,
                    },
                    "implements": type_info.implements,
                    "annotations": type_info.annotations,
                }

        return definition

    def findReferences(self, symbol: str) -> Iterable[Reference]:
        """Find all references including cross-file references."""
        references = list(super().findReferences(symbol))

        # Add cross-file references
        definition = self.getDefinition(symbol)
        if definition:
            cross_refs = self.cross_file_analyzer.find_all_references(
                symbol, definition.get("defined_in", "")
            )

            for ref in cross_refs:
                references.append(Reference(file=ref.source_file, line=ref.line_number))

        return references

    def search(self, query: str, opts: SearchOpts | None = None) -> Iterable[SearchResult]:
        """Enhanced search with Java-aware features."""
        # First use base search
        results = list(super().search(query, opts))

        # If query looks like a qualified name, try exact match
        if "." in query:
            # Try as fully qualified class name
            if query in self.type_analyzer.type_registry:
                _ = self.type_analyzer.type_registry[query]

                # Find file containing this type
                for file_path, symbols in self._file_symbols.items():
                    for symbol in symbols:
                        if symbol["qualified_name"] == query:
                            results.insert(
                                0,
                                SearchResult(
                                    file=file_path,
                                    start_line=symbol["line"],
                                    end_line=symbol["line"],
                                    snippet=symbol["signature"],
                                ),
                            )
                            break

        return results

    def analyze_imports(self, file_path: Path) -> List[ImportInfo]:
        """Analyze imports in a Java file."""
        str_path = str(file_path)
        return self._import_statements.get(str_path, [])

    def get_package_structure(self) -> Dict[str, Set[str]]:
        """Get the package structure of the project."""
        return self._package_structure.copy()

    def get_class_hierarchy(self, class_name: str) -> Dict[str, Any]:
        """Get the complete class hierarchy for a given class."""
        hierarchy = {
            "class": class_name,
            "extends": [],
            "implements": [],
            "extended_by": [],
            "implemented_by": [],
        }

        type_info = self.type_analyzer.get_type_info(class_name, "")
        if type_info:
            hierarchy["extends"] = type_info.super_types

            if isinstance(type_info, JavaTypeInfo):
                hierarchy["implements"] = type_info.implements

        # Find classes that extend this one
        for type_name, info in self.type_analyzer.type_registry.items():
            if class_name in info.super_types:
                hierarchy["extended_by"].append(type_name)

            if isinstance(info, JavaTypeInfo) and class_name in info.implements:
                hierarchy["implemented_by"].append(type_name)

        return hierarchy
