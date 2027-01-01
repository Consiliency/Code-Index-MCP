"""Adapter to convert TreeSitter Chunker CodeChunk to Code-Index-MCP formats."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, Iterator, Mapping, Optional, Tuple

try:
    from chunker import CodeChunk
    from chunker.parser import acquire_parser
except Exception:
    CodeChunk = None  # type: ignore[assignment,misc]

from ..plugin_base import SymbolDef

__all__ = ["ChunkerAdapter", "get_adapter"]

#: Types that the chunker finds but leaves without a usable name, with the kind to store.
#: Their name is read from the syntax tree (Consiliency/Code-Index-MCP#218).
#: Only types: a lookup gives one answer, and a module, constant, macro or property often
#: has the name of a function (``mod parse;`` and ``fn parse``) and would hide it.
#: A Rust ``impl`` is not listed either: it adds to a type and has no name of its own.
_DECLARED_KINDS: Dict[str, Dict[str, Optional[str]]] = {
    "rust": {
        "struct_item": "struct",
        "enum_item": "enum",
        "union_item": "union",
        "trait_item": "trait",
        "type_item": "type",
    },
    "swift": {
        "class_declaration": "class",  # Or struct, enum, actor: see ``_declared_kind``.
        "protocol_declaration": "protocol",
        "property_declaration": None,  # ``class var x`` is no class named ``var``.
    },
    "kotlin": {
        "class_declaration": "class",  # Or interface, enum: see ``_declared_kind``.
        "object_declaration": "object",
    },
}

#: Code inside a function or another body. A type declared there must not hide one outside.
_CODE_BLOCKS = {"block", "statements"}


def _declared_kind(node: Any, language: str) -> Optional[str]:
    """The kind of a listed declaration, or None if it declares no symbol."""
    kind = _DECLARED_KINDS[language][node.type]
    if node.type == "class_declaration":
        if language == "swift":
            keyword = node.child_by_field_name("declaration_kind")
            kind = keyword.type if keyword is not None else kind
            return None if kind == "extension" else kind
        keywords = {child.type for child in node.children if not child.is_named}
        return next((word for word in ("interface", "enum") if word in keywords), kind)
    if kind == "type" and node.parent is not None and node.parent.type == "declaration_list":
        # An alias in an ``impl`` or a ``trait`` often repeats the name of the type it
        # stands for (``type Error = Error;``) and would hide that type.
        owner = node.parent.parent
        return kind if owner is not None and owner.type == "mod_item" else None
    return kind


def _whole_name(found: Any) -> str:
    """The name at a node, with letters next to it that the grammar does not know.

    The Kotlin grammar knows no Chinese characters and no Korean syllables. It takes
    ``する`` for the name in ``fun 計算する()``, with an error before it.
    """
    name: str = found.text.decode("utf-8")
    before, after = found.prev_sibling, found.next_sibling
    if not (
        before is not None and before.is_error and before.end_byte == found.start_byte
    ) and not (after is not None and after.is_error and after.start_byte == found.end_byte):
        return name
    text, offset = found.parent.text, found.start_byte - found.parent.start_byte
    start = len(text[:offset].decode("utf-8"))
    words = re.finditer(r"\w+", text.decode("utf-8"))
    whole = next((word.group() for word in words if word.end() > start), name)
    return whole if name in whole and whole.isidentifier() else name


def _declared_name(node: Any, language: str, broken: bool) -> Optional[str]:
    """The declared name of a node, or None if it has none or a doubtful one.

    ``broken``: the file has a syntax error.
    """
    if language == "kotlin":  # This grammar has no field for the name.
        found = next((c for c in node.children if c.type == "type_identifier"), None)
    else:
        found = node.child_by_field_name("name")
    if found is None:
        return None
    # After a keyword without a name, the parser takes a word of the next line for it:
    # ``struct``, new line, ``fn foo() {}``. No name is better than that one.
    name, before = found.text.decode("utf-8"), found.prev_sibling
    if language == "kotlin" and (whole := _whole_name(found)) != name:
        return whole
    if before is not None and (
        before.is_error or (broken and before.end_point[0] < found.start_point[0])
    ):
        return None
    return name or None


def _split_functions(root: Any) -> Iterator[Tuple[Tuple[int, int, str], Tuple[str, str]]]:
    """Every Kotlin function that the chunker would give only a part of its name."""
    pending = [root]
    while pending:
        node = pending.pop()
        pending.extend(node.children)
        if node.type == "function_declaration":
            found = next((c for c in node.children if c.type == "simple_identifier"), None)
            if found is not None and (name := _whole_name(found)) != found.text.decode("utf-8"):
                yield (node.start_byte, node.end_byte, node.type), (name, "function")


def _declarations(content: str, language: str) -> Dict[Tuple[int, int, str], Tuple[Any, Any]]:
    """Name and kind of every listed declaration outside code, by span and node type."""
    listed = _DECLARED_KINDS.get(language)
    found: Dict[Tuple[int, int, str], Tuple[Any, Any]] = {}
    if not listed:
        return found
    with acquire_parser(language) as parser:
        root = parser.parse(content.encode("utf-8")).root_node
    if language == "kotlin" and root.has_error and not content.isascii():
        found.update(_split_functions(root))
    pending = [root]
    while pending:
        node = pending.pop()
        if node.type not in _CODE_BLOCKS:
            pending.extend(node.children)
        if node.type in listed:
            kind = _declared_kind(node, language)
            found[node.start_byte, node.end_byte, node.type] = (
                _declared_name(node, language, root.has_error) if kind else None,
                kind,
            )
    return found


class ChunkerAdapter:
    """Adapter to convert TreeSitter Chunker CodeChunk to internal formats."""

    def _get_symbol_name(self, chunk: CodeChunk) -> Optional[str]:
        """Extract a stable symbol name across chunker metadata versions.

        None if there is none. The node type is never a name: nobody declared it.
        """
        import re

        metadata: Mapping[str, Any] = chunk.metadata or {}

        name = metadata.get("name")
        if isinstance(name, str) and name:
            return name

        signature = metadata.get("signature")
        if isinstance(signature, Mapping):
            signature_name = signature.get("name")
            if isinstance(signature_name, str) and signature_name:
                return signature_name

        # Some languages (e.g. Go) store the exported name in 'exports' list
        exports = metadata.get("exports")
        if isinstance(exports, list) and exports:
            first = exports[0]
            if isinstance(first, str) and first:
                return first

        first_line = chunk.content.split("\n", 1)[0].strip()
        if first_line:
            if first_line.startswith(("def ", "class ")):
                head = first_line.split()[1]
                return head.split("(")[0].split(":")[0]
            # Go method: func (recv Type) MethodName(...)
            m = re.match(r"func\s+\([^)]+\)\s+(\w+)\s*\(", first_line)
            if m:
                return m.group(1)
            # Go function: func FuncName(...)
            m = re.match(r"func\s+(\w+)\s*\(", first_line)
            if m:
                return m.group(1)

        return None

    def _get_signature(self, chunk: CodeChunk, name: Optional[str] = None) -> Any:
        """Extract signature text across chunker metadata versions.

        ``name`` replaces the name in the metadata, which can be only a part of it.
        """
        metadata: Mapping[str, Any] = chunk.metadata or {}
        signature = metadata.get("signature")
        if isinstance(signature, str) and signature:
            return signature
        if isinstance(signature, Mapping):
            name = name or signature.get("name")
            parameters = signature.get("parameters") or []
            if isinstance(name, str) and name:
                param_names = []
                if isinstance(parameters, list):
                    for parameter in parameters:
                        if isinstance(parameter, Mapping):
                            param_name = parameter.get("name")
                            if isinstance(param_name, str) and param_name:
                                param_names.append(param_name)
                return f"{name}({', '.join(param_names)})"

        lines = chunk.content.split("\n")
        return lines[0].strip() if lines else ""

    def _get_kind(self, chunk: CodeChunk) -> str:
        """Normalize chunk kinds for internal symbol consumers."""
        metadata: Mapping[str, Any] = chunk.metadata or {}
        raw_kind = metadata.get("kind") or metadata.get("type") or chunk.node_type
        _KIND_MAP = {
            "function_definition": "function",
            "function_declaration": "function",
            "function_item": "function",
            "method_declaration": "method",
            "class_definition": "class",
            "class_declaration": "class",
            "type_declaration": "type",
            "type_spec": "type",
            "interface_type": "interface",
        }
        return _KIND_MAP.get(str(raw_kind), str(raw_kind))

    def named_chunks(
        self, content: str, chunks: Iterable[CodeChunk], language: str
    ) -> Iterator[Tuple[CodeChunk, str, str]]:
        """Yield each chunk of ``content`` that declares a symbol, with its name and kind.

        A chunk without a name is left out. Its text is stored all the same.
        """
        declarations = _declarations(content, language)
        for chunk in chunks:
            key = (chunk.byte_start, chunk.byte_end, chunk.node_type)
            name, kind = declarations.get(key) or (
                self._get_symbol_name(chunk),
                self._get_kind(chunk),
            )
            if name:
                yield chunk, name, kind

    def chunk_to_symbol_dict(self, chunk: CodeChunk, name: str, kind: str) -> Dict:
        """Convert a named CodeChunk to the symbol dictionary format.

        Returns:
            Dict with keys: symbol, kind, line, end_line, span, signature
        """
        return {
            "symbol": name,
            "kind": kind,
            "line": chunk.start_line,
            "end_line": chunk.end_line,
            "span": [chunk.start_line, chunk.end_line],
            "signature": self._get_signature(chunk, name if chunk.language == "kotlin" else None),
        }

    def chunk_to_symbol_def(self, chunk: CodeChunk) -> SymbolDef:
        """Convert a CodeChunk to a SymbolDef.

        Args:
            chunk: CodeChunk from treesitter-chunker

        Returns:
            SymbolDef with complete symbol information
        """
        symbol_name = self._get_symbol_name(chunk) or ""
        signature = self._get_signature(chunk)

        # Extract docstring if available
        doc = chunk.metadata.get("docstring", None)

        return SymbolDef(
            symbol=symbol_name,
            kind=self._get_kind(chunk),
            language=chunk.language,
            signature=signature,
            doc=doc,
            defined_in=chunk.file_path,
            line=chunk.start_line,
            span=(chunk.start_line, chunk.end_line),
        )


# Singleton instance
_adapter: ChunkerAdapter | None = None


def get_adapter() -> ChunkerAdapter:
    """Get singleton ChunkerAdapter instance.

    Returns:
        ChunkerAdapter instance
    """
    global _adapter
    if _adapter is None:
        _adapter = ChunkerAdapter()
    return _adapter
