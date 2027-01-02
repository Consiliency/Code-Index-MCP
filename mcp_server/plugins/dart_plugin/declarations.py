"""The declarations of a Dart file, from its syntax tree (Consiliency/Code-Index-MCP#232)."""

from __future__ import annotations

import re
from typing import Any, Iterator, List, Optional, Tuple

from chunker.parser import acquire_parser

from ...interfaces.plugin_interfaces import SymbolDefinition

_TYPE_KINDS = {
    "class_definition": "class",
    "enum_declaration": "enum",
    "mixin_declaration": "mixin",
    "extension_declaration": "extension",
    "extension_type_declaration": "extension_type",
    "type_alias": "typedef",
}
_CONSTRUCTORS = {
    "constructor_signature",
    "constant_constructor_signature",
    "factory_constructor_signature",
    "redirecting_factory_constructor_signature",
}
_ACCESSORS = {
    "getter_signature": "getter",
    "setter_signature": "setter",
    "operator_signature": "operator",
}
_VARIABLES = {
    "initialized_identifier_list",
    "static_final_declaration_list",
    "identifier_list",
}
#: They hold one declaration each, between the annotations and the body beside them.
_WRAPPERS = {"declaration", "method_signature"}
_DIRECTIVES = {"import_or_export", "library_name", "part_directive", "part_of_directive"}
_COMMENTS = {"comment", "documentation_comment"}
_FLUTTER_METHODS = {
    "build": "build_method",
    "initState": "lifecycle_method",
    "dispose": "lifecycle_method",
}

#: No name. Near an error the parser takes ``if (a) {`` for a function.
_RESERVED = frozenset(
    "assert break case catch class const continue default do else enum extends false final "
    "finally for if in is new null rethrow return super switch this throw true try var void "
    "while with".split()
)

#: Line comments and raw texts. An unfinished one goes to the end of the file, so that no
#: search starts again for it.
_RAW = r"//[^\n]*|(?<![\w$])r(?:'''.*?(?:'''|\Z)|\"\"\".*?(?:\"\"\"|\Z)|'[^'\n]*'?|\"[^\"\n]*\"?)"
#: The same, block comments and other texts, without a look at what is nested in them.
_TEXTS = re.compile(
    _RAW + r"|/\*.*?(?:\*/|\Z)|'''(?:[^\\]|\\.)*?(?:'''|\Z)|\"\"\"(?:[^\\]|\\.)*?(?:\"\"\"|\Z)"
    r"|'(?:[^'\\\n]|\\.)*'?|\"(?:[^\"\\\n]|\\.)*\"?",
    re.DOTALL,
)
_QUOTES = ("'''", '"""', "'", '"')
#: What can come next in code, in a ``${...}``, in a block comment, and after each quote.
_NEXT = {
    "": re.compile("|".join((_RAW, r"/\*", *_QUOTES)), re.DOTALL),
    "{": re.compile("|".join((_RAW, r"/\*", *_QUOTES, "[{}]")), re.DOTALL),
    "/*": re.compile(r"/\*|\*/"),
    **{
        quote: re.compile(rf"\\.|\$\{{|{quote}" + (r"|\n" if len(quote) == 1 else ""), re.DOTALL)
        for quote in _QUOTES
    },
}
#: The start of a type, or a character that matters in the line up to its body.
_HEADER_PARTS = re.compile(
    r"(?<![\w$.])(?P<kind>class|enum|mixin|extension[ \t]+type|extension)[ \t]+"
    r"(?P<const>const[ \t]+)?"
    r"(?P<name>(?!(?:as|class|extends|implements|in|is|on|with)\b)[\w$]+)"
    r"|(?<=[\w$>])\.[\w$]+(?=\()"
    r"|[][(){}<>;=]"
)
#: The constructors of Dart 3.13 ``const new named()`` and ``factory(int a) => ...``.
_CONSTRUCTOR_PARTS = re.compile(
    r"const[ \t]+(?=new[ \t]+\w)"
    r"|(?<=[{};])\s*(?:const\s+)?factory(?=[ \t]*\([^();]*\)\s*(?:=|\{))"
)


def _without_texts(source: str) -> str:
    """The code without comments and texts, which can hold code that holds texts."""
    parts: List[str] = []
    inside: List[str] = []  # The open quotes, braces and comments.
    start = at = done = 0
    while found := _NEXT[inside[-1] if inside else ""].search(source, at):
        text, at = found[0], found.end()
        if not inside:
            start = found.start()
        if text in _QUOTES and not (inside and inside[-1] == text):
            inside.append(text)
        elif text in {"{", "${", "/*"}:
            inside.append(text.lstrip("$"))
        elif inside and (text in _QUOTES or text in {"}", "\n", "*/"}):
            inside.pop()
        if not inside:
            parts += [source[done:start], re.sub(r"[^\n]", " ", source[start:at])]
            done = at
    # After a text without an end: each line for itself.
    return "".join(parts) + _TEXTS.sub(lambda t: re.sub(r"[^\n]", " ", t[0]), source[done:])


def _with_older_syntax(source: str) -> Tuple[str, List[Tuple[str, str, int]]]:
    """Write what is new in Dart 3.13 as the grammar knows it, on the same lines.

    The grammar knows neither ``class A extends B;`` nor constructors in the header, such
    as ``class const A.named(final int x) { ... }``, nor those of ``_CONSTRUCTOR_PARTS``.
    Also returns kind, name and line of every type.
    """
    edits: List[Tuple[int, int, str]] = []
    types: List[Tuple[str, str, int]] = []
    plain = _without_texts(source)
    for part in _CONSTRUCTOR_PARTS.finditer(plain):
        if part[0].endswith("factory"):
            edits.append((part.end(), part.end(), " new"))
        else:
            edits.append((*part.span(), ""))
    line, counted = 1, 0
    header, group, angles, depth = False, None, 0, 0
    for part in _HEADER_PARTS.finditer(plain):
        text, start, end = part[0], part.start(), part.end()
        if part["name"]:
            line, counted = line + plain.count("\n", counted, start), start
            kind = "_".join(part["kind"].split())
            types.append((kind, part["name"], line))
            header, group, angles, depth = True, None, 0, 0
            has_constructor = kind in {"class", "enum"}
            if part["const"] and has_constructor:
                edits.append((*part.span("const"), ""))
        elif not header:
            continue
        elif text in "([{" and (depth or text != "{"):
            if not depth and not angles and has_constructor:
                group = start
            depth += 1
        elif text in ")]}":
            depth -= 1
            header = depth >= 0
            if not depth and group is not None:
                edits.append((group, end, re.sub(r"[^\n]", "", source[group:end])))
                group = None
        elif depth:
            continue
        elif text in "<>":
            angles += 1 if text == "<" else -1
        elif text[0] == ".":
            if not angles and has_constructor:
                edits.append((start, end, ""))
        else:
            if text == ";":
                edits.append((start, end, "{}"))
            header = False
    parts, last = [], 0
    for start, end, new in sorted(edits):
        parts += [source[last:start], new]
        last = end
    return "".join(parts) + source[last:], types


def _parse(source: str) -> Any:
    with acquire_parser("dart") as parser:
        return parser.parse(source.encode("utf-8")).root_node


def _first(node: Any, *types: str) -> Any:
    return next((child for child in node.children if child.type in types), None)


def _text(node: Any) -> str:
    return str(node.text.decode("utf-8"))


def _type_name(node: Any) -> Any:
    """The node of the name of a type, or None if it has none or a doubtful one."""
    if node.type == "type_alias":
        names: List[Any] = []
        for child in node.children:
            if child.type == "type_identifier":
                names.append(child)
            elif child.type in {"=", "formal_parameter_list"}:
                # ``typedef A = B;``, and the older ``typedef B A();``
                return names[-1] if names else None
        return None
    found = node.child_by_field_name("name") or _first(node, "identifier")
    if found is None and (mixed := _first(node, "mixin_application_class")) is not None:
        found = _first(mixed, "identifier")
    if found is not None and node.has_error:
        # ``class``, new line, ``String f() {}``: the parser takes ``String`` for the
        # missing name.
        keyword = _first(node, "class", "enum", "mixin", "extension")
        if keyword is not None and keyword.end_point[0] < found.start_point[0]:
            return None
    return found


def _class_kind(node: Any) -> str:
    parent = node.child_by_field_name("superclass")
    names = (
        [child for child in parent.children if child.type == "type_identifier"] if parent else []
    )
    base = _text(names[-1]) if names else ""  # After the prefix in ``material.State``.
    if base.endswith("Widget"):
        return "widget"
    if base == "State":
        return "state"
    return "abstract_class" if _first(node, "abstract") is not None else "class"


def _method_kind(name: str, scope: str) -> str:
    return _FLUTTER_METHODS.get(name, "method") if scope in {"widget", "state"} else "method"


def _callable(node: Any, owner: str, scope: str) -> Optional[Tuple[str, str, Any]]:
    """Kind, name and node of the name of a function or member."""
    if node.type == "operator_signature":
        keyword = _first(node, "operator")
        after = [child for child in node.children if child.start_byte >= keyword.end_byte]
        sign = []
        for child in after:
            if child.type == "formal_parameter_list":
                break
            sign.append(_text(child))
        return ("operator", "".join(sign), after[0]) if sign else None
    if node.type in _CONSTRUCTORS:
        names = []
        for child in node.children:
            if child.type == "formal_parameter_list":
                break  # After it, ``= Other.named`` can follow.
            names += [child] if child.type == "identifier" else []
        if not names:
            return None
        first, last = _text(names[0]), _text(names[-1])
        if first in {owner, "new"} or "factory" in node.type:
            return "constructor", last if last != "new" else owner, names[-1]
        # ``call() {}`` without a type looks like a constructor to the grammar.
        if len(names) > 1 or node.has_error:
            return None
        return _method_kind(last, scope), last, names[0]
    found = node.child_by_field_name("name")
    if found is None:
        return None
    if node.has_error and node.children[0] == found:
        return None  # ``expect(a, 1);`` near an error looks like a function without a type.
    name = _text(found)
    if node.type in _ACCESSORS:
        return _ACCESSORS[node.type], name, found
    if scope == "code":
        return "local_function", name, found
    if scope == "file":
        return "function", name, found
    if _text(node.children[0]) == "new":  # ``new named(int a);`` of Dart 3.13
        return "constructor", name, found
    return _method_kind(name, scope), name, found


def _documentation(comments: List[str]) -> Optional[str]:
    lines = [
        re.sub(r"^(?:///|/\*\*|\*(?!/))|\*/$", "", line.strip()).strip()
        for comment in comments
        for line in comment.splitlines()
    ]
    return "\n".join(lines).strip() or None


def _members(node: Any) -> Iterator[Any]:
    for child in node.children:
        if child.type in _WRAPPERS:
            yield from child.children
        else:
            yield child


def declarations(source: str, file_path: str) -> List[SymbolDefinition]:
    """Every type, function, member and top-level variable, in the order of the lines.

    A member is named ``Type.member``. A function inside another one has the name of the
    outermost one before its own, so that deep nesting does not make long names.
    """
    source = source.replace("\0", " ")  # The parser takes a NUL for the end of the file.
    # Before the first look at the tree: the parser needs very long for many errors.
    source, types = _with_older_syntax(source)
    root = _parse(source)
    data = source.encode("utf-8")
    symbols: List[SymbolDefinition] = []

    def add(found: Any, name: str, kind: str, owner: str, signature: bytes) -> SymbolDefinition:
        text = _TEXTS.sub(
            lambda part: " " if part[0].startswith("/") else part[0], signature.decode("utf-8")
        )
        line = found.start_point[0] + 1
        symbols.append(
            SymbolDefinition(
                symbol=f"{owner}.{name}" if owner else name,
                file_path=file_path,
                start_line=line,
                end_line=line,
                column=found.start_point[1],
                symbol_type=kind,
                signature=" ".join(text.split()),
                docstring=_documentation(docs),
                scope=owner or None,
            )
        )
        return symbols[-1]

    # The node, the name that its declarations belong to, and where they are: in the file,
    # in a type (then its kind), or in code.
    pending: List[Tuple[Any, str, str]] = [(root, "", "file")]
    while pending:
        node, owner, scope = pending.pop()
        # Of the current declaration: comments, first byte, modifiers and symbols.
        docs: List[str] = []
        start: Optional[int] = None
        constant = False
        current: List[SymbolDefinition] = []
        for child in _members(node):
            if child.type in _COMMENTS:
                docs += [_text(child)] if child.type == "documentation_comment" else []
                continue
            if child.type in {"annotation", "{", "}"}:
                continue
            if start is None:
                start = child.start_byte
            inside = (owner, "code")
            ends = child.type in {";", "function_body"} or child.type in _DIRECTIVES
            if scope != "code" and child.type in _TYPE_KINDS:
                found, body = _type_name(child), child.child_by_field_name("body")
                body = body or _first(child, "class_body", "enum_body", "extension_body")
                kind = _TYPE_KINDS[child.type]
                if kind == "class":
                    kind = _class_kind(child)
                name = _text(found) if found is not None else ""
                if name:
                    first = next(
                        part
                        for part in child.children
                        if part.type not in _COMMENTS and part.type != "annotation"
                    )
                    signature = data[first.start_byte : body.start_byte if body else child.end_byte]
                    current = [add(found, name, kind, "", signature.rstrip(b"; \n"))]
                if body is not None:
                    pending.append((body, name, kind))
                ends = True
            elif child.type == "function_signature" or (
                scope != "code" and (child.type in _CONSTRUCTORS or child.type in _ACCESSORS)
            ):
                if scope == "file" and child.type in _CONSTRUCTORS:
                    continue  # A part of broken code.
                called = _callable(child, owner, scope)
                if called and called[1] and called[1] not in _RESERVED:
                    kind, name, found = called
                    signature = data[start : child.end_byte]
                    current = [add(found, name, kind, owner, signature)]
            elif scope != "code" and (
                child.type in _VARIABLES
                # ``external int a;`` in a type
                or child.type == "identifier"
                and child.parent.type == "declaration"
            ):
                kind = "property"
                for variable in child.children or [child]:
                    found = (
                        variable
                        if variable.type == "identifier"
                        else _first(variable, "identifier")
                    )
                    name = _text(found) if found is not None else ""
                    if not name or name in _RESERVED:
                        continue
                    if scope == "file":
                        kind = "constant" if constant or name.isupper() else "variable"
                    signature = data[start : child.start_byte] + b" " + found.text
                    current.append(add(found, name, kind, owner, signature))
                    pending.append((variable, current[-1].symbol, "code"))
            else:
                constant = constant or child.type == "const_builtin"
                if current and scope != "code":
                    inside = (current[-1].symbol, "code")
                elif child.type == "ERROR":
                    inside, start = (owner, scope), None
                if child.children:
                    pending.append((child, *inside))
            if ends:
                for symbol in current:
                    symbol.end_line = child.end_point[0] + 1
                docs, start, constant, current = [], None, False, []
    if root.has_error:
        # The parser can lose a type in the code around an error.
        known = {symbol.symbol for symbol in symbols}
        symbols += [
            SymbolDefinition(name, file_path, line, line, 0, kind, f"{kind} {name}")
            for kind, name, line in types
            if name not in known
        ]
    return sorted(symbols, key=lambda symbol: symbol.start_line)
