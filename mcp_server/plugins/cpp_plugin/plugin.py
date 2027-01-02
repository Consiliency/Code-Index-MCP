from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language as _get_ts_language

from ...interfaces.plugin_interfaces import (
    ICppPlugin,
    ILanguageAnalyzer,
    IndexedFile,
)
from ...interfaces.plugin_interfaces import SearchResult as InterfaceSearchResult
from ...interfaces.plugin_interfaces import (
    SymbolDefinition,
    SymbolReference,
)
from ...interfaces.shared_interfaces import Error, Result
from ...plugin_base import (
    IndexShard,
    IPlugin,
    Reference,
    SearchOpts,
    SearchResult,
    SymbolDef,
)
from ...storage.sqlite_store import SQLiteStore
from ...utils.fuzzy_indexer import FuzzyIndexer
from ...utils.treesitter_wrapper import node_text, source_lines
from .declarations import declarations, declared_name, parse

logger = logging.getLogger(__name__)

#: Words before the type in a signature.
_MODIFIERS = {"constexpr", "explicit", "extern", "inline", "mutable", "static", "virtual"}


class Plugin(IPlugin, ICppPlugin, ILanguageAnalyzer):
    """C++ language plugin for code intelligence."""

    lang = "cpp"

    def __init__(self, sqlite_store: Optional[SQLiteStore] = None) -> None:
        """Initialize the C++ plugin.

        Args:
            sqlite_store: Optional SQLite store for persistence
        """
        # Initialize parser
        self._parser = Parser()

        # Load C++ language grammar
        self._language = _get_ts_language("cpp")
        self._parser.language = self._language

        # Initialize indexer and storage
        self._indexer = FuzzyIndexer(sqlite_store=sqlite_store)
        self._sqlite_store = sqlite_store
        self._repository_id = None

        # Symbol cache for faster lookups
        self._symbol_cache: Dict[str, List[SymbolDef]] = {}

        # Content cache for reference lookup (avoids filesystem scan)
        self._indexed_content: Dict[str, str] = {}

        # Create or get repository if SQLite is enabled
        if self._sqlite_store:
            self._repository_id = self._sqlite_store.create_repository(
                str(Path.cwd()), Path.cwd().name, {"language": "cpp"}
            )

        # Pre-index existing files
        if os.getenv("MCP_SKIP_PLUGIN_PREINDEX", "false").lower() != "true":
            self._preindex()

    def _preindex(self) -> None:
        """Pre-index all supported files in the current directory."""
        patterns = [
            "*.cpp",
            "*.cc",
            "*.cxx",
            "*.c++",
            "*.hpp",
            "*.h",
            "*.hh",
            "*.h++",
            "*.hxx",
        ]
        _excluded = {
            "htmlcov",
            ".venv",
            "venv",
            "node_modules",
            "__pycache__",
            ".git",
            "dist",
            "build",
            "cmake-build",
            "out",
            "bin",
            "obj",
            ".vscode",
            ".idea",
            "test_workspace",
        }
        for pattern in patterns:
            for path in Path(".").rglob(pattern):
                if any(part in _excluded for part in path.parts):
                    continue
                try:
                    text = path.read_text(encoding="utf-8")
                    self._indexer.add_file(str(path), text)
                except Exception as e:
                    logger.warning(f"Failed to pre-index {path}: {e}")
                    continue

    def supports(self, path: str | Path) -> bool:
        """Check if this plugin supports the given file."""
        suffixes = {".cpp", ".cc", ".cxx", ".c++", ".hpp", ".h", ".hh", ".h++", ".hxx"}
        return Path(path).suffix.lower() in suffixes

    def indexFile(self, path: str | Path, content: str) -> IndexShard:
        """Parse and index a C++ file."""
        if isinstance(path, str):
            path = Path(path)

        self._indexer.add_file(str(path), content)

        # Parse the file
        symbols = declarations(parse(self._parser, content).root_node)

        # Store file in SQLite if available
        file_id = None
        if self._sqlite_store and self._repository_id:
            import hashlib

            file_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            rel_path = str(
                path.relative_to(Path.cwd())
                if path.is_absolute() and path.is_relative_to(Path.cwd())
                else path
            )
            file_id = self._sqlite_store.store_file(
                self._repository_id,
                str(path),
                rel_path,
                language="cpp",
                size=len(content),
                hash=file_hash,
            )

        if self._sqlite_store and file_id:
            for symbol in symbols:
                symbol_id = self._sqlite_store.store_symbol(
                    file_id,
                    symbol["symbol"],
                    symbol["kind"],
                    symbol["span"][0],
                    symbol["span"][1],
                    signature=symbol["signature"],
                )
                self._indexer.add_symbol(
                    symbol["symbol"],
                    str(path),
                    symbol["line"],
                    {"symbol_id": symbol_id, "file_id": file_id},
                )

        # Cache symbols and content for quick lookup
        cache_key = str(path)
        lines = source_lines(content)
        self._symbol_cache[cache_key] = [self._symbol_to_def(s, str(path), lines) for s in symbols]
        self._indexed_content[cache_key] = content

        return {"file": str(path), "symbols": symbols, "language": self.lang}

    def _symbol_to_def(self, symbol: Dict[str, Any], file_path: str, lines: List[str]) -> SymbolDef:
        """Convert internal symbol representation to SymbolDef."""
        # Extract documentation if available
        doc = None
        if "line" in symbol:
            # Try to extract documentation comment above the symbol
            line_idx = symbol["line"] - 1
            if line_idx > 0:
                # Look for C++ style comments
                doc_lines = []

                # Check for /// or //! style comments
                for i in range(line_idx - 1, max(0, line_idx - 10), -1):
                    line = lines[i].strip()
                    if line.startswith("///") or line.startswith("//!"):
                        doc_lines.insert(0, line[3:].strip())
                    elif not line or not line.startswith("//"):
                        break

                if doc_lines:
                    doc = "\n".join(doc_lines)
                else:
                    # Look for /** */ style comments
                    for i in range(line_idx - 1, max(0, line_idx - 20), -1):
                        line = lines[i].strip()
                        if line.endswith("*/"):
                            # Found end of block comment, extract it
                            comment_lines = []
                            for j in range(i, max(0, i - 50), -1):
                                comment_lines.insert(0, lines[j])
                                if lines[j].strip().startswith("/**"):
                                    # Parse the comment
                                    comment = "\n".join(comment_lines)
                                    # Remove comment markers
                                    comment = re.sub(r"^\s*\*/?", "", comment, flags=re.MULTILINE)
                                    doc = comment.strip()
                                    break
                            break

        return {
            "symbol": symbol["symbol"],
            "kind": symbol["kind"],
            "language": self.lang,
            "signature": symbol["signature"],
            "doc": doc,
            "defined_in": file_path,
            "line": symbol.get("line", 1),
            "span": symbol.get("span", (symbol.get("line", 1), symbol.get("line", 1) + 1)),
        }

    def getDefinition(self, symbol: str) -> SymbolDef | None:
        """Get the definition of a symbol."""
        # First check cache
        for file_path, symbols in self._symbol_cache.items():
            for sym_def in symbols:
                if sym_def["symbol"] == symbol or sym_def["symbol"].endswith(f"::{symbol}"):
                    return sym_def

        # Search in all supported files
        patterns = [
            "*.cpp",
            "*.cc",
            "*.cxx",
            "*.c++",
            "*.hpp",
            "*.h",
            "*.hh",
            "*.h++",
            "*.hxx",
        ]
        for pattern in patterns:
            for path in Path(".").rglob(pattern):
                try:
                    # Skip build directories
                    if any(
                        part in path.parts for part in ["build", "cmake-build", "out", "bin", "obj"]
                    ):
                        continue

                    content = path.read_text(encoding="utf-8")
                    shard = self.indexFile(path, content)

                    for sym in shard["symbols"]:
                        if sym["symbol"] == symbol or sym["symbol"].endswith(f"::{symbol}"):
                            return self._symbol_to_def(sym, str(path), source_lines(content))
                except Exception:
                    continue

        return None

    def findReferences(self, symbol: str) -> list[Reference]:
        """Find all references to a symbol."""
        refs: List[Reference] = []
        seen: Set[Tuple[str, int]] = set()

        def _search_in(path_str: str, content: str) -> None:
            lines = source_lines(content)
            for i, line in enumerate(lines):
                patterns_to_check = [symbol]
                if "::" in symbol:
                    patterns_to_check.append(symbol.split("::")[-1])
                for pattern_str in patterns_to_check:
                    pat = r"\b" + re.escape(pattern_str) + r"\b"
                    if re.search(pat, line):
                        line_no = i + 1
                        key = (path_str, line_no)
                        if key not in seen:
                            refs.append(Reference(file=path_str, line=line_no))
                            seen.add(key)
                        break

        if self._indexed_content:
            for path_str, content in self._indexed_content.items():
                try:
                    _search_in(path_str, content)
                except Exception:
                    continue
            return refs

        # Fall back to filesystem scan when no files have been indexed
        file_patterns = [
            "*.cpp",
            "*.cc",
            "*.cxx",
            "*.c++",
            "*.hpp",
            "*.h",
            "*.hh",
            "*.h++",
            "*.hxx",
        ]
        for pattern in file_patterns:
            for path in Path(".").rglob(pattern):
                try:
                    if any(
                        part in path.parts for part in ["build", "cmake-build", "out", "bin", "obj"]
                    ):
                        continue
                    content = path.read_text(encoding="utf-8")
                    _search_in(str(path), content)
                except Exception:
                    continue

        return refs

    def search(self, query: str, opts: SearchOpts | None = None) -> Iterable[SearchResult]:
        """Search for code snippets matching a query."""
        limit = 20
        if opts and "limit" in opts:
            limit = opts["limit"]

        # Semantic search not implemented yet
        if opts and opts.get("semantic"):
            return []

        # Use fuzzy indexer for search
        return self._indexer.search(query, limit=limit)

    def get_indexed_count(self) -> int:
        """Return the number of indexed files."""
        # Count unique files in the symbol cache
        return len(self._symbol_cache)

    # ========================================
    # ICppPlugin Interface Implementation
    # ========================================

    @property
    def name(self) -> str:
        """Get the plugin name"""
        return "C++ Plugin"

    @property
    def supported_extensions(self) -> List[str]:
        """Get list of file extensions this plugin supports"""
        return [".cpp", ".cc", ".cxx", ".c++", ".hpp", ".h", ".hh", ".h++", ".hxx"]

    @property
    def supported_languages(self) -> List[str]:
        """Get list of programming languages this plugin supports"""
        return ["cpp", "c++"]

    def can_handle(self, file_path: str) -> bool:
        """Check if this plugin can handle the given file"""
        return self.supports(file_path)

    def index(self, file_path: str, content: Optional[str] = None) -> Result[IndexedFile]:
        """Index a file and extract symbols"""
        try:
            if content is None:
                content = Path(file_path).read_text(encoding="utf-8")

            # Use existing indexFile method
            shard = self.indexFile(file_path, content)

            # Convert to IndexedFile format
            symbols = []
            for symbol_data in shard["symbols"]:
                _line = symbol_data.get("line", 1)
                _span = symbol_data.get("span", (_line, _line))
                symbol_def = SymbolDefinition(
                    symbol=symbol_data["symbol"],
                    file_path=file_path,
                    start_line=_line,
                    end_line=_span[1] if isinstance(_span, tuple) else _line,
                    column=0,  # Tree-sitter doesn't provide column easily
                    symbol_type=symbol_data["kind"],
                    signature=symbol_data.get("signature"),
                    docstring=None,  # Will be extracted separately
                    scope=self._get_scope_from_symbol(symbol_data["symbol"]),
                )
                symbols.append(symbol_def)

            indexed_file = IndexedFile(
                file_path=file_path,
                last_modified=Path(file_path).stat().st_mtime,
                size=len(content),
                symbols=symbols,
                language=self.lang,
                encoding="utf-8",
            )

            return Result.success_result(indexed_file)

        except Exception as e:
            error = Error(
                code="CPP_INDEX_ERROR",
                message=f"Failed to index C++ file: {str(e)}",
                details={"file_path": file_path, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def get_definition(
        self, symbol: str, context: Dict[str, Any]
    ) -> Result[Optional[SymbolDefinition]]:
        """Get the definition of a symbol"""
        try:
            definition = self.getDefinition(symbol)
            if definition is None:
                return Result.success_result(None)

            _def_line = definition["line"]
            _def_span = definition.get("span", (_def_line, _def_line))
            symbol_def = SymbolDefinition(
                symbol=definition["symbol"],
                file_path=definition["defined_in"],
                start_line=_def_line,
                end_line=_def_span[1] if isinstance(_def_span, tuple) else _def_line,
                column=0,
                symbol_type=definition["kind"],
                signature=definition["signature"],
                docstring=definition.get("doc"),
                scope=self._get_scope_from_symbol(definition["symbol"]),
            )

            return Result.success_result(symbol_def)

        except Exception as e:
            error = Error(
                code="CPP_DEFINITION_ERROR",
                message=f"Failed to get definition: {str(e)}",
                details={"symbol": symbol, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def get_references(self, symbol: str, context: Dict[str, Any]) -> Result[List[SymbolReference]]:
        """Get all references to a symbol"""
        try:
            references = self.findReferences(symbol)
            symbol_refs = [
                SymbolReference(
                    symbol=symbol,
                    file_path=ref.file,
                    start_line=ref.start_line,
                    end_line=ref.end_line,
                    column=0,
                    context=None,
                )
                for ref in references
            ]

            return Result.success_result(symbol_refs)

        except Exception as e:
            error = Error(
                code="CPP_REFERENCES_ERROR",
                message=f"Failed to find references: {str(e)}",
                details={"symbol": symbol, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def search_with_result(
        self, query: str, options: Dict[str, Any]
    ) -> Result[List[InterfaceSearchResult]]:
        """Search for code patterns"""
        try:
            # Convert options to SearchOpts format
            opts = SearchOpts()
            if "limit" in options:
                opts["limit"] = options["limit"]
            if "semantic" in options:
                opts["semantic"] = options["semantic"]

            # Use the fuzzy indexer search method to avoid infinite recursion
            results = self._indexer.search(query, limit=options.get("limit", 20))

            search_results = [
                InterfaceSearchResult(
                    file_path=result["file"],
                    start_line=result["line"],
                    end_line=result["line"],
                    column=0,
                    snippet=result["snippet"],
                    match_type="fuzzy",
                    score=1.0,
                    context=None,
                )
                for result in results
            ]

            return Result.success_result(search_results)

        except Exception as e:
            error = Error(
                code="CPP_SEARCH_ERROR",
                message=f"Failed to search: {str(e)}",
                details={"query": query, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def validate_syntax(self, content: str) -> Result[bool]:
        """Validate syntax of code content"""
        try:
            # Use Tree-sitter to parse and check for errors
            tree = self._parser.parse(content.encode("utf-8"))
            root = tree.root_node

            # Check for parse errors
            def has_errors(node: Node) -> bool:
                if node.has_error:
                    return True
                for child in node.children:
                    if has_errors(child):
                        return True
                return False

            is_valid = not has_errors(root)
            return Result.success_result(is_valid)

        except Exception as e:
            error = Error(
                code="CPP_SYNTAX_ERROR",
                message=f"Failed to validate syntax: {str(e)}",
                details={"exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def get_completions(self, file_path: str, line: int, column: int) -> Result[List[str]]:
        """Get code completions at a position"""
        # Basic implementation - in a real plugin this would be more sophisticated
        try:
            completions = []

            # Add common C++ keywords
            cpp_keywords = [
                "class",
                "struct",
                "namespace",
                "template",
                "typename",
                "public",
                "private",
                "protected",
                "virtual",
                "override",
                "const",
                "static",
                "inline",
                "constexpr",
                "auto",
                "if",
                "else",
                "for",
                "while",
                "do",
                "switch",
                "case",
                "return",
                "break",
                "continue",
                "try",
                "catch",
                "throw",
            ]

            # Add symbols from the current file context
            if file_path in self._symbol_cache:
                for symbol_def in self._symbol_cache[file_path]:
                    completions.append(symbol_def["symbol"])

            completions.extend(cpp_keywords)
            completions = list(set(completions))  # Remove duplicates

            return Result.success_result(completions)

        except Exception as e:
            error = Error(
                code="CPP_COMPLETION_ERROR",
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

    def resolve_includes(self, file_path: str) -> Result[List[str]]:
        """Resolve #include directives"""
        try:
            content = Path(file_path).read_text(encoding="utf-8")
            tree = self._parser.parse(content.encode("utf-8"))
            root = tree.root_node

            includes = []

            def extract_includes(node: Node) -> None:
                if node.type == "preproc_include":
                    # Extract the include path
                    for child in node.children:
                        if child.type in ["string_literal", "system_lib_string"]:
                            include_path = node_text(child)
                            # Remove quotes or angle brackets
                            include_path = include_path.strip('"<>')
                            includes.append(include_path)

                for child in node.children:
                    extract_includes(child)

            extract_includes(root)
            return Result.success_result(includes)

        except Exception as e:
            error = Error(
                code="CPP_INCLUDE_ERROR",
                message=f"Failed to resolve includes: {str(e)}",
                details={"file_path": file_path, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def parse_templates(self, content: str) -> Result[List[SymbolDefinition]]:
        """Parse template definitions"""
        try:
            tree = self._parser.parse(content.encode("utf-8"))
            root = tree.root_node

            templates = []
            lines = source_lines(content)

            def extract_templates(node: Node) -> None:
                if node.type == "template_declaration":
                    # Extract template parameters and declaration
                    params_node = node.child_by_field_name("parameters")
                    decl_node = None

                    # Find the actual declaration (class, function, etc.)
                    for child in node.children:
                        if child.type in [
                            "class_specifier",
                            "struct_specifier",
                            "function_declaration",
                            "function_definition",
                        ]:
                            decl_node = child
                            break

                    if decl_node:
                        name = self._extract_template_name(decl_node, content)
                        if name:
                            template_params = ""
                            if params_node:
                                template_params = node_text(params_node)

                            _tline = node.start_point[0] + 1
                            line = lines[node.start_point[0]]
                            symbol_def = SymbolDefinition(
                                symbol=name,
                                file_path="",  # Will be set by caller
                                start_line=_tline,
                                end_line=node.end_point[0] + 1,
                                column=len(
                                    line.encode("utf-8")[: node.start_point[1]].decode("utf-8")
                                ),
                                symbol_type="template",
                                signature=f"template{template_params} {node_text(decl_node)[:100]}...",
                                docstring=None,
                                scope=None,
                            )
                            templates.append(symbol_def)

                for child in node.children:
                    extract_templates(child)

            extract_templates(root)
            return Result.success_result(templates)

        except Exception as e:
            error = Error(
                code="CPP_TEMPLATE_ERROR",
                message=f"Failed to parse templates: {str(e)}",
                details={"exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    # ========================================
    # ILanguageAnalyzer Interface Implementation
    # ========================================

    def parse_imports(self, content: str) -> Result[List[str]]:
        """Parse import statements from content (C++ includes)"""
        # Reuse the resolve_includes logic
        try:
            tree = self._parser.parse(content.encode("utf-8"))
            root = tree.root_node

            includes = []

            def extract_includes(node: Node) -> None:
                if node.type == "preproc_include":
                    for child in node.children:
                        if child.type in ["string_literal", "system_lib_string"]:
                            include_path = node_text(child)
                            include_path = include_path.strip('"<>')
                            includes.append(include_path)

                for child in node.children:
                    extract_includes(child)

            extract_includes(root)
            return Result.success_result(includes)

        except Exception as e:
            error = Error(
                code="CPP_IMPORTS_ERROR",
                message=f"Failed to parse imports: {str(e)}",
                details={"exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def extract_symbols(self, content: str) -> Result[List[SymbolDefinition]]:
        """Extract all symbols from content"""
        try:
            symbols = declarations(parse(self._parser, content).root_node)

            symbol_defs = [
                SymbolDefinition(
                    symbol=s["symbol"],
                    file_path="",  # Will be set by caller
                    start_line=s.get("line", 1),
                    end_line=s.get("span", (s.get("line", 1), s.get("line", 1)))[1],
                    column=0,
                    symbol_type=s["kind"],
                    signature=s.get("signature"),
                    docstring=None,
                    scope=self._get_scope_from_symbol(s["symbol"]),
                )
                for s in symbols
            ]

            return Result.success_result(symbol_defs)

        except Exception as e:
            error = Error(
                code="CPP_SYMBOLS_ERROR",
                message=f"Failed to extract symbols: {str(e)}",
                details={"exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def resolve_type(self, symbol: str, context: Dict[str, Any]) -> Result[Optional[str]]:
        """Resolve the type of a symbol"""
        try:
            # Look up the symbol definition
            definition = self.getDefinition(symbol)
            if definition:
                # Try to extract type from signature
                signature = definition.get("signature", "")
                if definition["kind"] == "function" or definition["kind"] == "method":
                    # For functions, return type is usually at the beginning
                    parts = [part for part in signature.split() if part not in _MODIFIERS]
                    if parts:
                        return Result.success_result(parts[0])
                elif definition["kind"] == "field":
                    # For fields, type is usually before the name
                    parts = [part for part in signature.split() if part not in _MODIFIERS]
                    if len(parts) >= 2:
                        return Result.success_result(parts[0])

            return Result.success_result(None)

        except Exception as e:
            error = Error(
                code="CPP_TYPE_ERROR",
                message=f"Failed to resolve type: {str(e)}",
                details={"symbol": symbol, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    def get_call_hierarchy(
        self, symbol: str, context: Dict[str, Any]
    ) -> Result[Dict[str, List[str]]]:
        """Get call hierarchy for a symbol"""
        try:
            # Basic implementation - find who calls this symbol and what it calls
            calls_to = []  # Functions this symbol calls
            called_by = []  # Functions that call this symbol

            # Find references to get called_by
            references = self.findReferences(symbol)
            for ref in references:
                # This is a simplified approach
                called_by.append(f"{ref.file}:{ref.start_line}")

            # For calls_to, we'd need more sophisticated analysis
            # This would require parsing the function body and finding function calls

            hierarchy = {"calls_to": calls_to, "called_by": called_by}

            return Result.success_result(hierarchy)

        except Exception as e:
            error = Error(
                code="CPP_HIERARCHY_ERROR",
                message=f"Failed to get call hierarchy: {str(e)}",
                details={"symbol": symbol, "exception": str(e)},
                timestamp=datetime.now(),
            )
            return Result.error_result(error)

    # ========================================
    # Helper Methods
    # ========================================

    def _get_scope_from_symbol(self, symbol: str) -> Optional[str]:
        """Extract scope/namespace from a qualified symbol name"""
        if "::" in symbol:
            parts = symbol.split("::")
            if len(parts) > 1:
                return "::".join(parts[:-1])
        return None

    def _extract_template_name(self, node: Node, content: str) -> Optional[str]:
        """Extract name from a template declaration node"""
        if node.type in ["class_specifier", "struct_specifier"]:
            name_node = node.child_by_field_name("name")
            if name_node:
                return node_text(name_node)
        elif node.type in ["function_declaration", "function_definition"]:
            declarator = node.child_by_field_name("declarator")
            if declarator:
                name, _function = declared_name(declarator)
                return node_text(name) if name is not None else None
        return None
