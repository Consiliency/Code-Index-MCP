"""What a C++ file declares, from its syntax tree (Consiliency/Code-Index-MCP#231).

The C plugin uses this too: it owns ``.h``, and many of those files are C++.
"""

from __future__ import annotations

import re
from codecs import BOM_UTF8
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from tree_sitter import Node, Parser, Tree

from ...core.parse_failures import SECONDARY_KEY
from ...utils.treesitter_wrapper import node_text

#: Comments, texts and directives. Each form also matches without its end, so that no
#: text is searched twice.
_NO_CODE = re.compile(
    rb"""/\*.*?(?:\*/|\Z)|//[^\n]*|\bR"([^()\\\s]{0,16})\(.*?(?:\)\1"|\Z)"""
    rb"""|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?"""
    rb"""|^[ \t]*\#(?:\\\r?\n|/\*.*?(?:\*/|\Z)|[^\n])*""",
    re.DOTALL | re.MULTILINE,
)
#: C++ that no C header has, in text without the above, where blanks are single. Words such as
#: ``class``, ``new`` or ``template`` are names in C, so a word alone is no sign. Nor is
#: ``extern "C"``: C headers have it for C++ programs.
_CPP_SIGNS = re.compile(
    rb"""(?:^|[;{}>)])\ ?(?:
        class\ \w | (?:inline\ )?namespace\ ?[\w:]*\ ?\{ | template\ ?< | using\ [\w:]
        | (?:public|private|protected)(?:\ \w+)?\ ?:(?!:) | virtual\ [\w~:] | explicit\ ?[\w(]
        | friend\ \w | constexpr\ \w | (?:virtual\ )?~\w+\ ?\(
    )
    | \w\ ?::\ ?[\w~*] | \benum\ (?:class|struct)\ \w+\ ?[:{] | \b(?:struct|enum)\ \w+\ ?:\ ?[\w:]
    | \b(?:static|const|reinterpret|dynamic)_cast\ ?< | \bconst\ [\w:]+\ ?&
    | \)\ ?const\ ?(?:;|\{|noexcept\b|override\b|final\b|=\ ?0) | \)[\w\ ]*=\ ?(?:default|delete)\ ?;
    | \boperator\ ?(?:\(\ ?\)|[-+*/%^&|~!=<>,\[\]]{1,3})\ ?\(""",
    re.VERBOSE | re.MULTILINE,
)
#: ``@interface`` and the like: such a header stays with the C grammar.
_OBJECTIVE_C = re.compile(rb"^ ?@(?:interface|protocol|class|import|end)\b", re.MULTILINE)

#: Macros that the grammar takes for a name or a type, so that it misses what follows:
#: alone on a line (``FOO_NAMESPACE_BEGIN``) or before a declaration (``FOO_API void run()``),
#: unless it can be a type or the last name in a list; in ``class FOO_API Foo {``; and in
#: ``void FOO_CALL run() FOO_NOEXCEPT;``. ``A::~A() = default;`` outside the class is a
#: calculation for the grammar, and ``{}`` instead is none.
_MACROS = re.compile(
    rb"""^[ \t]*(?P<first>[A-Z_][A-Z0-9_]+(?:[ \t]*\([^()\n]*\))?)(?:
        [ \t\r]*$(?=\s*(?!\w+\s*\()[\w\[~])
        | [ \t]+(?=template\b | ~\w
            | (?:const[ \t]+)?(?!(?:operator|const|volatile)\b)[\w:]+(?:<[^<>;{}()\n]*>)?
              [ \t]*[*& \t][*& \t]*\w
            | (?:\w+::)*(?P<owner>\w+)(?:<[^<>;{}()\n]*>)?::~?(?P=owner)[ ]?\()
    )
    | \b(?:class|struct|union)(?P<name>(?:\s+[A-Z_][A-Z0-9_]*(?:\([^()]*\))?){1,4})
      (?=\s+(?!final\b)[A-Za-z_]\w*\s*(?:final\s*)?[:{<])
    | \)(?P<last>(?:\s*\b[A-Z_][A-Z0-9_]+(?:\([^()]*\))?){1,4})(?=\s*[;{])
    | \b(?:auto|bool|char|double|float|int|void)[*& \t]+(?P<call>[A-Z_][A-Z0-9_]+)(?=[ \t]+[\w:~]+[ ]?\()
    | \)\s*(?:noexcept\s*)?(?P<default>=\s*default)(?=\s*;)""",
    re.VERBOSE | re.MULTILINE,
)

#: ``\w`` knows only ASCII in bytes, and ``größe`` is a name too.
_LETTERS = bytes(range(128)) + b"x" * 128

_TYPES = {"class_specifier": "class", "struct_specifier": "struct", "union_specifier": "union"}
#: The nodes that are a name, and those a declarator can have around it.
_NAMES = (
    "destructor_name",
    "field_identifier",
    "identifier",
    "operator_cast",
    "operator_name",
    "type_identifier",
)
_AROUND_NAMES = (
    "array_declarator",
    "attributed_declarator",
    "init_declarator",
    "parenthesized_declarator",
    "qualified_identifier",
    "template_function",
    "template_method",
)
_MAX_DEPTH = 32
_MAX_TYPE_CHARS = 200


def _blank(text: bytes) -> bytes:
    return re.sub(rb"[^\r\n]", b" ", text)


def _code(content: str) -> bytes:
    """The text without comments, texts and directives, in ASCII. All positions stay."""
    source = content.encode("utf-8")
    if source.startswith(BOM_UTF8):
        source = b"   " + source[3:]
    source = source.translate(_LETTERS)
    return _NO_CODE.sub(lambda found: _blank(found.group()), source)


def is_cpp_header(content: str) -> bool:
    """Whether the text of a ``.h`` file is C++.

    Only the text counts, so a file has the same answer in every build. The cost grows with
    the file: blanks are joined first, and then no sign can match a long run.
    """
    code = re.sub(rb"\[\[[^\[\]]*\]\]", b" ", _code(content))  # C has ``[[gnu::packed]]`` too.
    code = re.sub(rb"\s+", lambda found: b"\n" if b"\n" in found.group() else b" ", code)
    return bool(_CPP_SIGNS.search(code)) and not _OBJECTIVE_C.search(code)


def parse(parser: Parser, content: str) -> Tree:
    """The syntax tree, without the macros that hide declarations. All positions stay."""
    source = bytearray(content.encode("utf-8"))
    for found in _MACROS.finditer(_code(content)):
        part = next(name for name, text in found.groupdict().items() if text and name != "owner")
        start, end = found.span(part)
        source[start:end] = _blank(source[start:end])
        if part == "default":
            source[start : start + 2] = b"{}"
    return parser.parse(bytes(source))


class _Scope(NamedTuple):
    """Where a node is."""

    names: Tuple[str, ...] = ()
    #: The class whose body this is, without template arguments.
    owner: Optional[str] = None
    template: str = ""
    #: ``struct Foo;`` may stand here, which is a declaration. ``struct Foo *x;`` is none.
    alone: bool = True

    def full(self, *names: str) -> str:
        return "::".join((*self.names, *names))

    def inside(self, name: str, owner: Optional[str] = None) -> _Scope:
        # Deeper names are left out: with all of them, the names outgrow the file.
        return _Scope((*self.names, name)[:_MAX_DEPTH], owner)


def _inner(declarator: Node) -> Optional[Node]:
    return (
        declarator.child_by_field_name("declarator")
        or declarator.child_by_field_name("name")
        or next(iter(declarator.named_children), None)
    )


def _find(declarator: Optional[Node], *kinds: str) -> Optional[Node]:
    """The outermost of these nodes on the way to the name in a declarator."""
    while declarator is not None and declarator.type not in kinds:
        declarator = _inner(declarator)
    return declarator


def declared_name(declarator: Optional[Node]) -> Tuple[Optional[Node], bool]:
    """The node with the name in a declarator, and whether that is a function."""
    function = pointer = False
    while declarator is not None and declarator.type not in _NAMES:
        if declarator.type == "function_declarator":
            # ``int (*run)(int)`` is a variable: between the name and this is a pointer.
            function, pointer = True, False
        elif declarator.type in ("pointer_declarator", "reference_declarator"):
            pointer = True
        elif declarator.type not in _AROUND_NAMES:
            return None, False
        declarator = _inner(declarator)
    if declarator is not None and declarator.type == "operator_cast":
        return declarator, True
    return declarator, function and not pointer


def _type_text(node: Optional[Node]) -> str:
    """A type as in a signature, without its body."""
    if node is None:
        return ""
    if node.type in _TYPES and node.child_by_field_name("body") is not None:
        name = node.child_by_field_name("name")
        return _TYPES[node.type] + (f" {node_text(name)}" if name is not None else "")
    return node_text(node)[:_MAX_TYPE_CHARS]


def _symbol(node: Node, name: str, kind: str, signature: str, **more: Any) -> Dict[str, Any]:
    line, end = node.start_point[0] + 1, node.end_point[0] + 1
    type_node = node.child_by_field_name("type")
    if type_node is not None and type_node.child_by_field_name("body") is not None:
        # In ``struct Foo {...} foo;`` the lines of the type are not those of ``foo``.
        declarator = node.child_by_field_name("declarator")
        line = declarator.start_point[0] + 1 if declarator is not None else line
    return {
        "symbol": name,
        "kind": kind,
        "signature": signature.strip(),
        "line": line,
        "span": (line, end),
        **more,
    }


def _function(
    node: Node,
    declarator: Node,
    name_node: Node,
    scope: _Scope,
    namespaces: Set[str],
    modifiers: List[str],
) -> Dict[str, Any]:
    name = node_text(name_node)
    if name_node.type == "operator_cast":
        name = name.split("(", 1)[0].strip()
    head = _find(declarator, "function_declarator", "abstract_function_declarator")
    qualifiers: List[str] = []  # ``["A", "B"]`` for ``A::B::run``.
    qualified = _find(declarator, "qualified_identifier")
    while qualified is not None and qualified.type == "qualified_identifier":
        outer = qualified.child_by_field_name("scope")
        if outer is not None:
            qualifiers.append(_without_arguments(node_text(outer)))
        qualified = qualified.child_by_field_name("name")
    owner = qualifiers[-1] if qualifiers else scope.owner
    if qualifiers and owner in namespaces:
        owner = None

    parameters = []
    listed = head.child_by_field_name("parameters") if head is not None else None
    for child in listed.named_children if listed is not None else ():
        if child.type == "variadic_parameter":
            parameters.append("...")
        elif child.type.endswith("parameter_declaration"):
            parameter, _ = declared_name(child.child_by_field_name("declarator"))
            words = [_type_text(child.child_by_field_name("type"))]
            words += [node_text(parameter)] if parameter is not None else []
            parameters.append(" ".join(words))
    signature = f"{name}({', '.join(parameters)})"
    if name.startswith("~"):
        kind, signature = "destructor", f"{name}()"
    elif owner is not None and name == owner:
        kind = "constructor"
    else:
        kind = "function" if owner is None else "method"
        result = node.child_by_field_name("type")
        signature = " ".join(
            [
                *(modifiers if scope.owner is not None else ()),
                *([_type_text(result)] if result is not None else ()),
                signature,
                *(
                    node_text(child)
                    for child in (head.children if head is not None else ())
                    if child.type in ("type_qualifier", "virtual_specifier")
                ),
            ]
        )
    more: Dict[str, Any] = {"is_template": bool(scope.template)}
    if kind == "constructor" or node.type != "function_definition":
        more[SECONDARY_KEY] = True
    return _symbol(
        node, scope.full(*qualifiers, name), kind, f"{scope.template}{signature}", **more
    )


def _without_arguments(name: str) -> str:
    return name.split("<", 1)[0].rsplit("::", 1)[-1].strip()


def _type(node: Node, scope: _Scope) -> Iterator[Dict[str, Any]]:
    """A class, struct, union or enum, and the values of an enum."""
    name_node = node.child_by_field_name("name")
    body = node.child_by_field_name("body")
    if name_node is None or (body is None and not scope.alone):
        return
    name = node_text(name_node)
    more: Dict[str, Any] = {} if body is not None else {SECONDARY_KEY: True}
    if node.type == "enum_specifier":
        scoped = any(child.type in ("class", "struct") for child in node.children)
        signature = f"enum {'class ' if scoped else ''}{name}"
        yield _symbol(node, scope.full(name), "enum", signature, **more)
        for child in body.named_children if body is not None else ():
            value = child.child_by_field_name("name") if child.type == "enumerator" else None
            if value is not None:
                text = node_text(value)
                full = scope.full(name, text)
                yield _symbol(child, full, "enumerator", text, **{SECONDARY_KEY: True})
        return
    bases = [
        node_text(base)
        for child in node.children
        if child.type == "base_class_clause"
        for base in child.named_children
        if base.type in ("type_identifier", "qualified_identifier")
    ]
    kind = _TYPES[node.type]
    signature = f"{scope.template}{kind} {name}" + (f" : {', '.join(bases)}" if bases else "")
    more["is_template"] = bool(scope.template)
    yield _symbol(node, scope.full(name), kind, signature, **more)


def _alias(
    node: Node, name_node: Node, scope: _Scope, kind: str, type_text: str, form: str
) -> Dict[str, Any]:
    name = node_text(name_node)
    # ``typedef struct Foo Foo;`` and ``using Foo = Bar::Foo;`` lead to the type of that name.
    more = {SECONDARY_KEY: True} if name in re.findall(r"\w+", type_text) else {}
    return _symbol(node, scope.full(name), kind, form.format(type_text, name), **more)


def _members(
    node: Node, scope: _Scope, namespaces: Set[str], variables: bool
) -> Iterator[Dict[str, Any]]:
    """The functions, fields and variables of one declaration."""
    declarators = node.children_by_field_name("declarator")
    words = [
        node_text(child)
        for child in (node.children if declarators else ())
        if child.type in ("virtual", "storage_class_specifier")
    ]
    modifiers = [word for word in ("virtual", "static") if word in words]
    for declarator in declarators:
        name_node, function = declared_name(declarator)
        if name_node is None or name_node.is_missing:
            continue
        if function:
            yield _function(node, declarator, name_node, scope, namespaces, modifiers)
        elif node.type != "function_definition" and (scope.owner is not None or variables):
            name = node_text(name_node)
            type_name = _type_text(node.child_by_field_name("type")) or "auto"
            signature = f"{'static ' if modifiers else ''}{type_name} {name}"
            if scope.owner is None:
                yield _symbol(node, scope.full(name), "variable", signature)
            else:
                yield _symbol(node, scope.full(name), "field", signature, **{SECONDARY_KEY: True})


def declarations(root: Node, *, variables: bool = False) -> List[Dict[str, Any]]:
    """Every symbol outside function bodies, in the order of the file.

    ``variables``: also those outside classes, which the C plugin finds in a header.
    """
    found: List[Dict[str, Any]] = []
    namespaces: Set[str] = set()  # ``a::run() {}`` is a method, unless ``a`` is one of them.
    pending: List[Tuple[Node, _Scope]] = [(root, _Scope())]
    while pending:
        node, scope = pending.pop()
        kind, inside = node.type, node.named_children
        name_node, type_node = node.child_by_field_name("name"), node.child_by_field_name("type")
        body = node.child_by_field_name("body")
        if kind in ("compound_statement", "initializer_list", "alias_declaration"):
            inside = []
            if kind == "alias_declaration" and name_node is not None:
                text = _type_text(type_node)
                found.append(_alias(node, name_node, scope, "type_alias", text, "using {1} = {0}"))
        elif kind == "template_declaration":
            parameters = node.child_by_field_name("parameters")
            text = node_text(parameters)[1:-1] if parameters is not None else ""
            scope = scope._replace(template=f"template<{text}> ")
        elif kind == "namespace_definition":
            inside = [] if body is None else body.named_children
            if name_node is not None:
                name = node_text(name_node)
                found.append(_symbol(node, name, "namespace", f"namespace {name}"))
                namespaces.update(name.split("::"))
                scope = scope.inside(name)
        elif kind in _TYPES or kind == "enum_specifier":
            found.extend(_type(node, scope))
            inside = [] if body is None or kind == "enum_specifier" else body.named_children
            if name_node is None:
                scope = _Scope(scope.names, scope.owner or "")
            else:
                name = node_text(name_node)
                scope = scope.inside(name, _without_arguments(name))
        elif kind == "type_definition":
            for declarator in node.children_by_field_name("declarator"):
                alias, _ = declared_name(declarator)
                if alias is not None:
                    text = _type_text(type_node)
                    found.append(_alias(node, alias, scope, "typedef", text, "typedef {0} {1}"))
            inside = [] if type_node is None else [type_node]
            scope = scope._replace(alone=False)
        elif kind in ("declaration", "field_declaration", "function_definition"):
            found.extend(_members(node, scope, namespaces, variables))
            inside = [] if type_node is None else [type_node]
            alone = node.child_by_field_name("declarator") is None
            scope = scope._replace(alone=alone, template="")
        elif kind == "friend_declaration":
            # It names something declared elsewhere, unless it has a body.
            inside = [child for child in inside if child.type == "function_definition"]
            scope = scope._replace(owner=None)
        pending.extend((child, scope) for child in reversed(inside))
    return found
