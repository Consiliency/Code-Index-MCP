from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

# Interfaces from shared interfaces
from ...interfaces.plugin_interfaces import (
    IDartPlugin,
    ILanguageAnalyzer,
    IndexedFile,
)
from ...interfaces.plugin_interfaces import SearchResult as SearchResultInterface
from ...interfaces.plugin_interfaces import (
    SymbolDefinition,
    SymbolReference,
)
from ...interfaces.shared_interfaces import Error, Result

# Base plugin interface from plugin_base.py
from ...plugin_base import (
    IndexShard,
    IPlugin,
    Reference,
    SearchOpts,
    SearchResult,
    SymbolDef,
)
from ...storage.sqlite_store import SQLiteStore

# Utilities
from ...utils.fuzzy_indexer import FuzzyIndexer
from .declarations import declarations

logger = logging.getLogger(__name__)

_TYPED_KINDS = {"variable", "constant", "property", "getter", "function", "method"}
_MODIFIERS = "abstract|augment|const|covariant|external|final|late|static|var"


class Plugin(IPlugin, IDartPlugin, ILanguageAnalyzer):
    """Complete Dart/Flutter plugin implementation.

    Implements both the base IPlugin interface and the IDartPlugin interface,
    providing comprehensive Dart language analysis including Flutter framework support.

    Features:
    - File extensions: .dart
    - Symbol extraction from the syntax tree: types, functions, members, variables
    - Flutter-specific features: widgets, state classes, build and lifecycle methods
    - Package imports and pub.dev dependencies
    """

    # Base IPlugin properties
    lang = "dart"

    def __init__(self, sqlite_store: Optional[SQLiteStore] = None) -> None:
        """Initialize the Dart/Flutter plugin.

        Args:
            sqlite_store: Optional SQLite store for persistence
        """
        # Initialize indexer and storage
        self._indexer = FuzzyIndexer(sqlite_store=sqlite_store)
        self._sqlite_store = sqlite_store
        self._repository_id = None

        # Symbol cache for faster lookups
        self._symbol_cache: Dict[str, List[SymbolDefinition]] = {}
        self._file_cache: Dict[str, IndexedFile] = {}

        # Current file context
        self._current_file: Optional[Path] = None

        # In-memory indexed content for reference search
        self._indexed_content: Dict[str, str] = {}

        # Create or get repository if SQLite is enabled
        if self._sqlite_store:
            self._repository_id = self._sqlite_store.create_repository(
                str(Path.cwd()), Path.cwd().name, {"language": "dart"}
            )

        # Pre-index existing files
        if os.getenv("MCP_SKIP_PLUGIN_PREINDEX", "false").lower() != "true":
            self._preindex()

    # ========================================
    # IDartPlugin Interface Implementation
    # ========================================

    @property
    def name(self) -> str:
        """Get the plugin name"""
        return "dart_plugin"

    @property
    def supported_extensions(self) -> List[str]:
        """Get list of file extensions this plugin supports"""
        return [".dart"]

    @property
    def supported_languages(self) -> List[str]:
        """Get list of programming languages this plugin supports"""
        return ["dart", "flutter"]

    def can_handle(self, file_path: str) -> bool:
        """Check if this plugin can handle the given file"""
        return Path(file_path).suffix == ".dart"

    def index(self, file_path: str, content: Optional[str] = None) -> Result[IndexedFile]:
        """Index a file and extract symbols using Result pattern"""
        try:
            if content is None:
                content = Path(file_path).read_text(encoding="utf-8")

            # Get file stats (if file exists) or use defaults
            path = Path(file_path)
            if path.exists():
                file_stats = path.stat()
                last_modified = file_stats.st_mtime
                size = file_stats.st_size
            else:
                # For in-memory content or non-existent files
                last_modified = datetime.now().timestamp()
                size = len(content) if content else 0

            # Extract symbols
            symbols = self._extract_all_symbols(content or "", file_path)

            # Create IndexedFile
            indexed_file = IndexedFile(
                file_path=file_path,
                last_modified=last_modified,
                size=size,
                symbols=symbols,
                language="dart",
                encoding="utf-8",
            )

            # Cache the result
            self._file_cache[file_path] = indexed_file
            self._symbol_cache[file_path] = symbols

            # Also update the legacy indexer
            if content is not None:
                self.indexFile(file_path, content)

            return Result.success_result(indexed_file)

        except Exception as e:
            error = Error(
                code="INDEXING_ERROR",
                message=f"Failed to index file {file_path}: {str(e)}",
                details={"file_path": file_path, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def get_definition(
        self, symbol: str, context: Dict[str, Any]
    ) -> Result[Optional[SymbolDefinition]]:
        """Get the definition of a symbol using Result pattern"""
        try:
            # First check cache
            for file_path, symbols in self._symbol_cache.items():
                for sym_def in symbols:
                    if sym_def.symbol == symbol or sym_def.symbol.endswith(f".{symbol}"):
                        return Result.success_result(sym_def)

            # Search in all Dart files
            definition = self._find_symbol_definition(symbol)
            return Result.success_result(definition)

        except Exception as e:
            error = Error(
                code="DEFINITION_ERROR",
                message=f"Failed to get definition for symbol {symbol}: {str(e)}",
                details={"symbol": symbol, "context": context, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def get_references(self, symbol: str, context: Dict[str, Any]) -> Result[List[SymbolReference]]:
        """Get all references to a symbol using Result pattern"""
        try:
            references = self._find_symbol_references(symbol)
            return Result.success_result(references)

        except Exception as e:
            error = Error(
                code="REFERENCES_ERROR",
                message=f"Failed to get references for symbol {symbol}: {str(e)}",
                details={"symbol": symbol, "context": context, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def search_with_result(
        self, query: str, options: Dict[str, Any]
    ) -> Result[List[SearchResultInterface]]:
        """Search for code patterns using Result pattern (IDartPlugin interface)"""
        try:
            limit = options.get("limit", 20)
            results = self._perform_search(query, limit)
            return Result.success_result(results)

        except Exception as e:
            error = Error(
                code="SEARCH_ERROR",
                message=f"Failed to search for query {query}: {str(e)}",
                details={"query": query, "options": options, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def validate_syntax(self, content: str) -> Result[bool]:
        """Validate syntax of Dart code content"""
        try:
            # Basic syntax validation using regex patterns
            # Check for balanced braces, quotes, and basic Dart syntax
            is_valid = self._validate_dart_syntax(content)
            return Result.success_result(is_valid)

        except Exception as e:
            error = Error(
                code="VALIDATION_ERROR",
                message=f"Failed to validate syntax: {str(e)}",
                details={"exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def get_completions(self, file_path: str, line: int, column: int) -> Result[List[str]]:
        """Get code completions at a position"""
        try:
            # Basic completion based on symbols in scope
            completions = self._get_dart_completions(file_path, line, column)
            return Result.success_result(completions)

        except Exception as e:
            error = Error(
                code="COMPLETION_ERROR",
                message=f"Failed to get completions: {str(e)}",
                details={
                    "file_path": file_path,
                    "line": line,
                    "column": column,
                    "exception": str(e),
                },
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    # Dart-specific interface methods
    def parse_flutter_widgets(self, content: str) -> Result[List[SymbolDefinition]]:
        """Parse Flutter widget definitions"""
        try:
            widgets = self._extract_flutter_widgets(content)
            return Result.success_result(widgets)

        except Exception as e:
            error = Error(
                code="WIDGET_PARSE_ERROR",
                message=f"Failed to parse Flutter widgets: {str(e)}",
                details={"exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def resolve_packages(self, file_path: str) -> Result[List[str]]:
        """Resolve package dependencies"""
        try:
            packages = self._resolve_dart_packages(file_path)
            return Result.success_result(packages)

        except Exception as e:
            error = Error(
                code="PACKAGE_RESOLVE_ERROR",
                message=f"Failed to resolve packages for {file_path}: {str(e)}",
                details={"file_path": file_path, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    # ILanguageAnalyzer interface methods
    def parse_imports(self, content: str) -> Result[List[str]]:
        """Parse import statements from content"""
        try:
            imports = self._extract_imports_list(content)
            return Result.success_result(imports)

        except Exception as e:
            error = Error(
                code="IMPORT_PARSE_ERROR",
                message=f"Failed to parse imports: {str(e)}",
                details={"exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def extract_symbols(self, content: str) -> Result[List[SymbolDefinition]]:
        """Extract all symbols from content"""
        try:
            symbols = self._extract_all_symbols(content, "temp_file.dart")
            return Result.success_result(symbols)

        except Exception as e:
            error = Error(
                code="SYMBOL_EXTRACT_ERROR",
                message=f"Failed to extract symbols: {str(e)}",
                details={"exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def resolve_type(self, symbol: str, context: Dict[str, Any]) -> Result[Optional[str]]:
        """Resolve the type of a symbol"""
        try:
            symbol_type = self._resolve_symbol_type(symbol, context)
            return Result.success_result(symbol_type)

        except Exception as e:
            error = Error(
                code="TYPE_RESOLVE_ERROR",
                message=f"Failed to resolve type for symbol {symbol}: {str(e)}",
                details={"symbol": symbol, "context": context, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def get_call_hierarchy(
        self, symbol: str, context: Dict[str, Any]
    ) -> Result[Dict[str, List[str]]]:
        """Get call hierarchy for a symbol"""
        try:
            hierarchy = self._get_dart_call_hierarchy(symbol, context)
            return Result.success_result(hierarchy)

        except Exception as e:
            error = Error(
                code="CALL_HIERARCHY_ERROR",
                message=f"Failed to get call hierarchy for symbol {symbol}: {str(e)}",
                details={"symbol": symbol, "context": context, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    # ========================================
    # Base IPlugin Interface Implementation
    # ========================================

    def supports(self, path: str | Path) -> bool:
        """Check if this plugin supports the given file"""
        return Path(path).suffix == ".dart"

    def indexFile(self, path: str | Path, content: str) -> IndexShard:
        """Parse and index a Dart file (legacy interface)"""
        if isinstance(path, str):
            path = Path(path)

        self._current_file = path
        self._indexer.add_file(str(path), content)
        self._indexed_content[str(path)] = content

        # Store file in SQLite if available
        file_id = None
        if self._sqlite_store and self._repository_id:
            import hashlib

            file_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            file_id = self._sqlite_store.store_file(
                self._repository_id,
                str(path),
                str(
                    path.relative_to(Path.cwd())
                    if path.is_absolute() and path.is_relative_to(Path.cwd())
                    else path
                ),
                language="dart",
                size=len(content),
                hash=file_hash,
            )

        # Extract symbols using legacy format
        symbols: List[Dict[str, Any]] = []
        imports: List[Dict[str, Any]] = []
        exports: List[Dict[str, Any]] = []

        self._extract_symbols_legacy(content, symbols, imports, exports, file_id)

        return {
            "file": str(path),
            "symbols": symbols,
            "language": self.lang,
            "imports": imports,
            "exports": exports,
        }

    def getDefinition(self, symbol: str) -> SymbolDef | None:
        """Get the definition of a symbol (legacy interface)"""
        # Convert from new format to legacy format
        result = self.get_definition(symbol, {})
        if result.success and result.value:
            sym_def = result.value
            return {
                "symbol": sym_def.symbol,
                "kind": sym_def.symbol_type,
                "language": self.lang,
                "signature": sym_def.signature or "",
                "doc": sym_def.docstring,
                "defined_in": sym_def.file_path,
                "line": sym_def.start_line,
                "span": (sym_def.start_line, sym_def.end_line),
            }
        return None

    def findReferences(self, symbol: str) -> list[Reference]:
        """Find all references to a symbol (legacy interface)"""
        result = self.get_references(symbol, {})
        if result.success and result.value:
            return [Reference(file=ref.file_path, line=ref.start_line) for ref in result.value]
        return []

    def search(self, query: str, opts: SearchOpts | None = None) -> Iterable[SearchResult]:
        """Search for code snippets matching a query (legacy interface)"""
        options = {}
        if opts:
            if "limit" in opts:
                options["limit"] = opts["limit"]
            if opts.get("semantic"):
                options["semantic"] = True

        # Call the internal search method directly to avoid name collision
        fuzzy_results = self._indexer.search(query, limit=options.get("limit", 20))

        # Convert to legacy format
        return [
            SearchResult(
                file=result["file"],
                start_line=result["line"],
                end_line=result["line"],
                snippet=result["snippet"],
            )
            for result in fuzzy_results
        ]

    def get_indexed_count(self) -> int:
        """Return the number of indexed files"""
        return len(self._file_cache)

    # ========================================
    # Private Implementation Methods
    # ========================================

    def _preindex(self) -> None:
        """Pre-index all Dart files in the current directory"""
        for path in Path(".").rglob("*.dart"):
            try:
                # Skip common build and cache directories
                if any(
                    part in path.parts for part in ["build", ".dart_tool", ".pub-cache", "packages"]
                ):
                    continue

                text = path.read_text(encoding="utf-8")
                self._indexer.add_file(str(path), text)
            except Exception as e:
                logger.warning(f"Failed to pre-index {path}: {e}")
                continue

    def _extract_all_symbols(self, content: str, file_path: str) -> List[SymbolDefinition]:
        """Extract all symbols and convert to SymbolDefinition format"""
        return declarations(content, file_path)

    def _extract_flutter_widgets(self, content: str) -> List[SymbolDefinition]:
        """Extract Flutter widget definitions specifically"""
        symbols = self._extract_all_symbols(content, "temp_file.dart")
        return [symbol for symbol in symbols if symbol.symbol_type == "widget"]

    def _resolve_dart_packages(self, file_path: str) -> List[str]:
        """Resolve package dependencies from imports and pubspec.yaml"""
        packages = set()

        try:
            # Read the file content
            content = Path(file_path).read_text(encoding="utf-8")

            # Extract package imports
            import_pattern = r"import\s+['\"]package:([^/]+)/"
            for match in re.finditer(import_pattern, content):
                packages.add(match.group(1))

            # Also try to read pubspec.yaml if available
            project_root = Path(file_path).parent
            while project_root != project_root.parent:
                pubspec_path = project_root / "pubspec.yaml"
                if pubspec_path.exists():
                    pubspec_content = pubspec_path.read_text(encoding="utf-8")
                    # Simple extraction of dependencies
                    dep_pattern = r"^\s*(\w+):\s*"
                    for match in re.finditer(dep_pattern, pubspec_content, re.MULTILINE):
                        dep_name = match.group(1)
                        if dep_name not in [
                            "dependencies",
                            "dev_dependencies",
                            "flutter",
                        ]:
                            packages.add(dep_name)
                    break
                project_root = project_root.parent

        except Exception as e:
            logger.warning(f"Failed to resolve packages for {file_path}: {e}")

        return list(packages)

    def _extract_imports_list(self, content: str) -> List[str]:
        """Extract import paths from content"""
        imports = []

        # Import pattern: import 'package:name/path.dart' or import 'relative/path.dart'
        import_pattern = r"import\s+['\"]([^'\"]+)['\"]"

        for match in re.finditer(import_pattern, content):
            import_path = match.group(1)
            imports.append(import_path)

        return imports

    def _find_symbol_definition(self, symbol: str) -> Optional[SymbolDefinition]:
        """Find the definition of a symbol across all files"""
        # Check in-memory indexed content first
        if self._indexed_content:
            for path_str, content in self._indexed_content.items():
                try:
                    symbols = self._extract_all_symbols(content, path_str)
                    for sym_def in symbols:
                        if sym_def.symbol == symbol or sym_def.symbol.endswith(f".{symbol}"):
                            return sym_def
                except Exception:
                    continue
            return None

        # Fall back to filesystem scan
        for path in Path(".").rglob("*.dart"):
            try:
                # Skip build and cache directories
                if any(
                    part in path.parts for part in ["build", ".dart_tool", ".pub-cache", "packages"]
                ):
                    continue

                content = path.read_text(encoding="utf-8")
                symbols = self._extract_all_symbols(content, str(path))

                for sym_def in symbols:
                    if sym_def.symbol == symbol or sym_def.symbol.endswith(f".{symbol}"):
                        return sym_def
            except Exception:
                continue

        return None

    def _find_symbol_references(self, symbol: str) -> List[SymbolReference]:
        """Find all references to a symbol"""
        references = []
        seen = set()

        def _search_content(path_str: str, content: str) -> None:
            lines = content.splitlines()
            for i, line in enumerate(lines):
                pattern = r"\b" + re.escape(symbol) + r"\b"
                for match in re.finditer(pattern, line):
                    line_no = i + 1
                    column = match.start()
                    key = (path_str, line_no, column)
                    if key not in seen:
                        ref = SymbolReference(
                            symbol=symbol,
                            file_path=path_str,
                            start_line=line_no,
                            end_line=line_no,
                            column=column,
                            context=line.strip(),
                        )
                        references.append(ref)
                        seen.add(key)

        # Use in-memory indexed content if available
        if self._indexed_content:
            for path_str, content in self._indexed_content.items():
                try:
                    _search_content(path_str, content)
                except Exception:
                    continue
            return references

        # Fall back to filesystem scan
        for path in Path(".").rglob("*.dart"):
            try:
                # Skip build and cache directories
                if any(
                    part in path.parts for part in ["build", ".dart_tool", ".pub-cache", "packages"]
                ):
                    continue

                content = path.read_text(encoding="utf-8")

                # Simple text search for references
                lines = content.splitlines()
                for i, line in enumerate(lines):
                    # Look for whole word matches
                    pattern = r"\b" + re.escape(symbol) + r"\b"
                    for match in re.finditer(pattern, line):
                        line_no = i + 1
                        column = match.start()
                        key = (str(path), line_no, column)
                        if key not in seen:
                            ref = SymbolReference(
                                symbol=symbol,
                                file_path=str(path),
                                start_line=line_no,
                                end_line=line_no,
                                column=column,
                                context=line.strip(),
                            )
                            references.append(ref)
                            seen.add(key)
            except Exception:
                continue

        return references

    def _perform_search(self, query: str, limit: int) -> List[SearchResultInterface]:
        """Perform a search and return results in the interface format"""
        # Use fuzzy indexer for basic search
        fuzzy_results = self._indexer.search(query, limit=limit)

        # Convert to interface format
        results = []
        for result in fuzzy_results:
            search_result = SearchResultInterface(
                file_path=result["file"],
                start_line=result["line"],
                end_line=result["line"],
                column=0,
                snippet=result["snippet"],
                match_type="fuzzy",
                score=1.0,
                context=None,
            )
            results.append(search_result)

        return results

    def _validate_dart_syntax(self, content: str) -> bool:
        """Basic Dart syntax validation using regex patterns"""
        try:
            # Check for balanced braces
            open_braces = content.count("{")
            close_braces = content.count("}")
            if open_braces != close_braces:
                return False

            # Check for balanced parentheses
            open_parens = content.count("(")
            close_parens = content.count(")")
            if open_parens != close_parens:
                return False

            # Check for balanced square brackets
            open_brackets = content.count("[")
            close_brackets = content.count("]")
            if open_brackets != close_brackets:
                return False

            # Check for unclosed string literals (basic check)
            # Count quotes that are not escaped
            single_quotes = len(re.findall(r"(?<!\\)'", content))
            double_quotes = len(re.findall(r'(?<!\\)"', content))

            if single_quotes % 2 != 0 or double_quotes % 2 != 0:
                return False

            return True

        except Exception:
            return False

    def _get_dart_completions(self, file_path: str, line: int, column: int) -> List[str]:
        """Get basic code completions"""
        completions = []

        try:
            # Basic Dart keywords
            dart_keywords = [
                "abstract",
                "as",
                "assert",
                "async",
                "await",
                "break",
                "case",
                "catch",
                "class",
                "const",
                "continue",
                "default",
                "do",
                "else",
                "enum",
                "extends",
                "false",
                "final",
                "finally",
                "for",
                "if",
                "implements",
                "import",
                "in",
                "is",
                "library",
                "new",
                "null",
                "return",
                "super",
                "switch",
                "this",
                "throw",
                "true",
                "try",
                "var",
                "void",
                "while",
                "with",
                "yield",
            ]

            # Flutter-specific completions
            flutter_widgets = [
                "Widget",
                "StatelessWidget",
                "StatefulWidget",
                "Container",
                "Column",
                "Row",
                "Text",
                "Button",
                "AppBar",
                "Scaffold",
                "MaterialApp",
                "CupertinoApp",
            ]

            # Get symbols from current file and project
            if file_path in self._symbol_cache:
                for symbol in self._symbol_cache[file_path]:
                    completions.append(symbol.symbol)

            completions.extend(dart_keywords)
            completions.extend(flutter_widgets)

        except Exception:
            pass

        return list(set(completions))  # Remove duplicates

    def _resolve_symbol_type(self, symbol: str, context: Dict[str, Any]) -> Optional[str]:
        """Resolve the type of a symbol"""
        definition = self._find_symbol_definition(symbol)
        if definition is None or not definition.signature:
            return None
        if definition.symbol_type not in _TYPED_KINDS:
            return None
        # ``static Future<int> load(String name)``
        name = re.escape(definition.symbol.rsplit(".", 1)[-1])
        before = re.split(rf"(?:\bget )?(?<![\w$]){name}(?![\w$])", definition.signature)[0]
        return re.sub(rf"\b(?:{_MODIFIERS})\s+", "", before).strip() or None

    def _get_dart_call_hierarchy(
        self, symbol: str, context: Dict[str, Any]
    ) -> Dict[str, List[str]]:
        """Get call hierarchy for a symbol"""
        hierarchy = {"calls": [], "called_by": []}

        try:
            # Find all references to this symbol
            references = self._find_symbol_references(symbol)

            # Categorize references as calls or called_by based on context
            for ref in references:
                # This is a simplified implementation
                # In a real implementation, you'd parse the context to determine
                # if this is a call site or a definition
                hierarchy["called_by"].append(f"{ref.file_path}:{ref.start_line}")

        except Exception:
            pass

        return hierarchy

    # ========================================
    # Legacy Format Support Methods
    # ========================================

    def _extract_symbols_legacy(
        self,
        content: str,
        symbols: List[Dict],
        imports: List[Dict],
        exports: List[Dict],
        file_id: Optional[int] = None,
    ) -> None:
        """Extract symbols in legacy format for backward compatibility"""
        # Extract imports and exports
        imports.extend(self._extract_imports_legacy(content))
        exports.extend(self._extract_exports_legacy(content))

        # Convert new format symbols to legacy format
        new_symbols = self._extract_all_symbols(content, str(self._current_file))

        for sym in new_symbols:
            legacy_symbol = {
                "symbol": sym.symbol,
                "kind": sym.symbol_type,
                "signature": sym.signature or "",
                "line": sym.start_line,
                "span": (sym.start_line, sym.end_line),
            }

            # Add any additional fields based on symbol type
            if sym.scope:
                legacy_symbol["class"] = sym.scope

            symbols.append(legacy_symbol)

            # Store in SQLite if available
            if self._sqlite_store and file_id:
                symbol_id = self._sqlite_store.store_symbol(
                    file_id,
                    sym.symbol,
                    sym.symbol_type,
                    sym.start_line,
                    sym.end_line,
                    signature=sym.signature,
                )
                self._indexer.add_symbol(
                    sym.symbol,
                    str(self._current_file),
                    sym.start_line,
                    {"symbol_id": symbol_id, "file_id": file_id},
                )

    def _extract_imports_legacy(self, content: str) -> List[Dict[str, Any]]:
        """Extract import statements in legacy format"""
        imports = []

        # Import pattern: import 'package:name/path.dart' as alias show/hide symbols;
        import_pattern = (
            r"import\s+['\"]([^'\"]+)['\"](?:\s+as\s+(\w+))?(?:\s+(show|hide)\s+([^;]+))?\s*;"
        )

        for match in re.finditer(import_pattern, content, re.MULTILINE):
            import_path = match.group(1)
            alias = match.group(2)
            show_hide = match.group(3)
            symbols = match.group(4)

            line_no = content[: match.start()].count("\n") + 1

            import_info = {"path": import_path, "line": line_no, "type": "import"}

            if alias:
                import_info["alias"] = alias
            if show_hide and symbols:
                symbol_list = [s.strip() for s in symbols.split(",")]
                import_info[show_hide] = symbol_list

            imports.append(import_info)

        return imports

    def _extract_exports_legacy(self, content: str) -> List[Dict[str, Any]]:
        """Extract export statements in legacy format"""
        exports = []

        # Export pattern
        export_pattern = r"export\s+['\"]([^'\"]+)['\"](?:\s+(show|hide)\s+([^;]+))?\s*;"

        for match in re.finditer(export_pattern, content, re.MULTILINE):
            export_path = match.group(1)
            show_hide = match.group(2)
            symbols = match.group(3)

            line_no = content[: match.start()].count("\n") + 1

            export_info = {"path": export_path, "line": line_no, "type": "export"}

            if show_hide and symbols:
                symbol_list = [s.strip() for s in symbols.split(",")]
                export_info[show_hide] = symbol_list

            exports.append(export_info)

        return exports
