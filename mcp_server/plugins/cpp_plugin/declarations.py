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
#: text is searched twice. ``"/*"`` in a directive starts no comment.
_NO_CODE = re.compile(
    rb"""/\*.*?(?:\*/|\Z)|//[^\n]*|\bR"([^()\\\s]{0,16})\(.*?(?:\)\1"|\Z)"""
    rb"""|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?"""
    rb"""|^[ \t]*(?P<directive>\#(?:\\\r?\n|/\*.*?(?:\*/|\Z)|//[^\n]*"""
    rb"""|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])'|[^\n])*)""",
    re.DOTALL | re.MULTILINE,
)
#: Signs of C++ in the text of a header without the above, where blanks are single. Each is
#: a whole construct: ``class``, ``template`` or ``operator`` are names in C, so a word alone
#: is no sign. Left out is what C has too: ``extern "C"``, since C23 ``constexpr int a = 1;``
#: and ``enum e : int {``, and what can be a calculation, such as ``(u32)~swab(x)``.
_CPP_SIGNS = re.compile(
    rb"""(?:^|[;{}>)])\s?(?:
        class\s\w | (?:inline\s)?namespace\b(?:\s[\w:]+){0,3}\s?\{ | using\s[\w:] | friend\s\w
        | template\s?<\s?(?:>|(?:typename|class|template)\b|[\w:]+\s(?:\w|\.\.\.))
        | (?:public|private|protected)(?:\s\w+)?\s?:(?!:) | virtual\s[\w~:]
        | explicit\s(?:operator\b|\w+\s?\() | inline\sconstexpr\s | constexpr\s[^;={}()]{0,200}\(
    )
    | \w\s?::\s?[\w~*] | \benum\s(?:class|struct)\s\w+\s?[:;{] | \bstruct\s\w+\s?:\s?[\w:]
    | \b(?:static|const|reinterpret|dynamic)_cast\s?< | \bconst\s[\w:]+\s?&
    | \)\s?(?:const\s?(?:;|\{|override\b|final\b|=\s?0)|(?:const\s?)?noexcept\b)
    | \)\s?(?:const\s?)?=\s?(?:default|delete)\s?;
    | (?:\w\s|(?<!-)>\s?|[&*]\s?)operator\s?(?:\(\s?\)|[-+*/%^&|~!=<>,\[\]]{1,3})\s?
      \(\s?(?:\)|const\b|[\w:]+(?:<[^<>;{}()]{0,200}>)?\s?[&*\w])""",
    re.VERBOSE | re.MULTILINE,
)
#: ``@interface`` and the like: such a header stays with the C grammar.
_OBJECTIVE_C = re.compile(rb"^ ?@(?:interface|protocol|class|import|end)\b", re.MULTILINE)
_CONDITION = re.compile(
    rb"#\s*(?P<word>(?:el)?if(?P<not>n)?(?:def)?|else|endif)\b(?P<rest>.*)", re.DOTALL
)
_NO_CPP = re.compile(rb"!\s*defined\s*\(?\s*__cplusplus\b")

#: What a macro or ``noexcept`` has in parentheses, a macro, and an attribute.
_PARTS = {
    b"args": rb"\((?:[^()]|\((?:[^()]|\([^()]*+\))*+\))*+\)",
    b"word": rb"[A-Z_][A-Z0-9_]++",
    b"attribute": rb"\[\[[^\[\]]*+\]\]",
}
_PARTS[b"macro"] = rb"%(word)s(?:[ \t]*+%(args)s)?+" % _PARTS
#: Macros that the grammar takes for a name or a type, so that it misses what follows:
#: alone on a ``line`` (``FOO_NAMESPACE_BEGIN``), unless that can be the type of a function or
#: the last name in a list; with ``values`` that no function has (``FOO(int, 0);``); ``first``
#: in a declaration (``FOO_API void run()``), unless it can be the type; before and after the
#: name in ``class FOO_API Foo FOO_FINAL {``; ``last`` after the parameters (``void run() const
#: FOO_LOCKS(a);``); in ``void FOO_CALL run()`` and ``int a GUARDED_BY(b);``.
#: ``T Foo::*run()`` has an error in the grammar. ``A::~A() = default;`` outside the class is a
#: calculation for it, and ``{}`` instead is none.
#: No two neighbouring parts match the same character, so the cost grows in line with the file.
_MACROS = re.compile(
    rb"""^[ \t]*+(?P<line>%(word)s
        (?:[ \t]*+%(args)s(?=[ \t\r]*+$\s*+[\w\[~}])
          | (?:[ \t]++%(word)s)*+(?=[ \t\r]*+$\s*+(?:operator\s++\w
              | (?!\w++\s*+\(|operator\b)[\w\[~]
              | %(word)s[ \t]*+%(args)s[ \t\r]*+$(?!\s*+\{)))))
    | ^[ \t]*+(?P<values>%(word)s\((?:[^(),=]*+,)++\s*+(?:-?\d[\w.]*+)?\s*+\)[ \t]*+;)
    | ^[ \t]*+(?:(?:(?:constexpr|extern|friend|inline|static|virtual)\b|%(attribute)s)[ \t]++)*+
      (?P<first>%(macro)s(?:[ \t]++%(macro)s){0,3})[ \t]++(?=(?:%(attribute)s[ \t]*+)*+
        (?:template\b | ~\w
          | (?:const[ \t]++)?(?!(?:operator|const|volatile|WINAPI|APIENTRY|CALLBACK)\b)[\w:]++
            (?:<(?:[^<>;{}]|<(?:[^<>;{}]|<[^<>;{}]*+>)*+>)*+>)?
            (?:[*& \t]++|(?<![A-Z0-9_])[*&\s]++)\w
          | (?:\w+::)*(?P<owner>\w+)(?:<[^<>;{}()\n]*+>)?::~?(?P=owner)[ ]?\())
    | \b(?:class|struct|union|enum(?:\s++(?:class|struct))?+)\b
      (?P<before>(?:\s++[A-Z_][A-Z0-9_]*+(?:\([^()]*+\))?){0,4})
      (?:(?=\s++(?:%(attribute)s\s*+)*+(?!final\b)[A-Za-z_]\w*+\s*+(?:final\s*+)?[:{<])
        | \s++(?:%(attribute)s\s*+)*+(?=[A-Z0-9_]*+[a-z])\w++
          (?P<after>\s++%(word)s(?:\([^()]*+\))?)(?=\s*+[:{]))
    | \)(?P<last>(?:\s*+(?:&&? | (?:const|volatile|override|final|mutable)\b
          | (?:noexcept|throw|%(word)s)\b(?:\s*+%(args)s)?+)){0,8}+)
      (?:\s*+(?P<default>=\s*+default)(?=\s*+;)
        | (?=\s*+(?:[;{] | =\s*+(?:0|delete)\s*+; | requires\b
              | :(?!:)\s*+[\w:]++(?:<[^<>;{}()]*+>)?\s*+[({])
            | \s++->))
    | \b(?:auto|bool|char|double|float|int|void)[*& \t]++(?P<call>%(word)s)
      (?=[ \t]++[\w:~]++[ ]?\()
    | \b(?P<windows>WINAPI|APIENTRY|CALLBACK)(?=[ \t]++\w++[ ]?\()
    | (?<=[\w>][ ])(?P<member>(?:\w++::)++)(?=\*\w++[ ]?\()
    | (?P<guard>\b(?:[A-Z]++_)*(?:GUARDED_BY|ACQUIRED_(?:AFTER|BEFORE))
      \((?:[^();]|\([^();]*+\))*+\))
    """ % _PARTS,
    re.VERBOSE | re.MULTILINE,
)
#: The macros in ``last``, which has other words too.
_LAST = re.compile(rb"\b(?:(?:noexcept|throw)|(?P<macro>%(word)s))\b(?:\s*+%(args)s)?+" % _PARTS)
#: Directives that the grammar cannot read there: ``class Foo``, ``#ifndef BAR``,
#: ``: public Foo``, ``#endif`` and ``{``, each on its line, and ``#if __has_include(<a>)``.
_DIRECTIVES = re.compile(
    rb"""^(?P<start>[ \t]*+\#[ \t]*+if[^\n]*+)\s*+[:,][^\#{};]*+
      (?P<end>\#[ \t]*+endif[^\n]*+)(?=\s*+\{)
    | (?:has_include|HAS_INCLUDE)(?:_next)?[ \t]*+\([ \t]*+(?P<include><[^<>\n]*+>)""",
    re.VERBOSE | re.MULTILINE,
)
#: So are ``#define`` and ``#include "values.def"`` between the values of an enum.
_ENUM_BODY = re.compile(rb"\benum\b[^;{}()]{0,200}\{([^{}]*+)\}")
_IN_ENUM = re.compile(rb"#\s*(?:define|include|undef)\b")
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
#: Limits for one name's prefix and for one signature. Without them both can outgrow the file.
_MAX_PREFIX = 400
_MAX_SIGNATURE = 1000
_COMMENTS = re.compile(
    r"""("(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?)|/\*.*?(?:\*/|\Z)|//[^\n]*|^[ \t]*#[^\n]*""",
    re.DOTALL | re.MULTILINE,
)


def _blank(text: bytes) -> bytes:
    return re.sub(rb"[^\r\n]", b" ", text)


def _ascii(content: str) -> bytes:
    """The text with the same positions, without a mark at its start."""
    source = content.encode("utf-8")
    if source.startswith(BOM_UTF8):
        source = b"   " + source[3:]
    return source.translate(_LETTERS)


def _code(content: str) -> bytes:
    """The text without comments, texts and directives. All positions stay."""
    return _NO_CODE.sub(lambda found: _blank(found.group()), _ascii(content))


def _code_of_c(content: str) -> bytes:
    """What C compilers see of a header: as above, without the parts only for C++.

    If nothing is left, all of it: ``#if __cplusplus >= 201103L`` is around many C++ headers.
    """
    source, parts, start = _ascii(content), [], 0
    # For each open ``#if``: this part is only for C++, and so are all that follow it.
    branches: List[Tuple[bool, bool]] = []
    hidden = 0
    for found in _NO_CODE.finditer(source):
        if not hidden:
            parts += [source[start : found.start()], b" "]
        start = found.end()
        condition = _CONDITION.match(found["directive"] or b"")
        if condition is None:
            continue
        word, rest = condition["word"], condition["rest"]
        later = False
        if not word.startswith(b"if"):
            if not branches:
                continue
            now, later = branches.pop()
            hidden -= now
            if word == b"endif":
                continue
        asks = word != b"else" and b"__cplusplus" in rest
        no_cpp = asks and bool(condition["not"] or _NO_CPP.search(rest))
        branches.append((later or (asks and not no_cpp), later or no_cpp))
        hidden += branches[-1][0]
    if not hidden:
        parts.append(source[start:])
    if code := b"".join(parts).strip():
        return code
    # C headers open and close a namespace like this, and have only macros in it.
    return re.sub(rb"\bnamespace\s+[\w:]+\s*\{", b"", _code(content))


def is_cpp_header(content: str) -> bool:
    """Whether the text of a ``.h`` file is C++.

    Only the text counts, so a file has the same answer in every build. A header with code
    for C and some C++ in ``#ifdef __cplusplus`` is a C header. The cost grows with
    the file: blanks are joined first, and then no sign can match a long run.
    """
    code = re.sub(rb"\[\[[^\[\]]*\]\]", b" ", _code_of_c(content))  # C has ``[[a::b]]`` too.
    code = re.sub(rb"\s+", lambda found: b"\n" if b"\n" in found.group() else b" ", code)
    if _OBJECTIVE_C.search(code):
        return False
    # ``~foo()`` is a calculation in C, unless ``foo`` is a struct.
    structs = set(re.findall(rb"\bstruct\s(\w+)", code))
    return bool(_CPP_SIGNS.search(code)) or not structs.isdisjoint(
        re.findall(rb"~(\w+)\s?\(\s?\)", code)
    )


def macro_spans(content: str) -> List[Tuple[str, int, int]]:
    """Which macro it is, where it starts and where it ends."""
    source, code, spans = _ascii(content), _code(content), []
    for found in _DIRECTIVES.finditer(source):
        spans += [(part, *found.span(part)) for part, text in found.groupdict().items() if text]
    for body in _ENUM_BODY.finditer(code):
        for found in _NO_CODE.finditer(source, *body.span(1)):
            if found["directive"] and _IN_ENUM.match(found["directive"]):
                spans.append(("directive", *found.span()))
    for found in _MACROS.finditer(code):
        for part, text in found.groupdict().items():
            if not text or part == "owner":
                continue
            start, end = found.span(part)
            if part != "last":
                spans.append((part, start, end))
                continue
            for word in _LAST.finditer(text):
                if word["macro"]:
                    spans.append((part, start + word.start(), start + word.end()))
    return spans


def parse(parser: Parser, content: str) -> Tree:
    """The syntax tree, without the macros that hide declarations. All positions stay."""
    source = bytearray(content.encode("utf-8"))
    for part, start, end in macro_spans(content):
        # ``__has_include()`` is an error, ``__has_include(name)`` is none.
        source[start:end] = b"x" * (end - start) if part == "include" else _blank(source[start:end])
        if part == "default":
            source[start : start + 2] = b"{}"
    return parser.parse(bytes(source))


class _Scope(NamedTuple):
    """Where a node is."""

    prefix: str = ""
    #: The class whose body this is, without template arguments.
    owner: Optional[str] = None
    template: str = ""
    #: ``struct Foo;`` may stand here, which is a declaration. ``struct Foo *x;`` is none.
    alone: bool = True

    def full(self, *names: str) -> str:
        return self.prefix + "::".join(names)

    def inside(self, name: str, owner: Optional[str] = None) -> _Scope:
        prefix = f"{self.prefix}{name}::"
        return _Scope(prefix if len(prefix) <= _MAX_PREFIX else self.prefix, owner)


def _shortened(text: str) -> str:
    return text if len(text) <= _MAX_SIGNATURE else f"{text[:_MAX_SIGNATURE]}..."


class _Source:
    """The text of a tree."""

    def __init__(self, root: Node) -> None:
        self._text, self._offset = root.text or b"", root.start_byte

    def text(self, start: int, end: int) -> str:
        """As in a signature: on one line, without comments and not too long."""
        end = min(end, start + 4 * _MAX_SIGNATURE) - self._offset
        text = self._text[start - self._offset : end].decode("utf-8", "replace")
        return _shortened(" ".join(_COMMENTS.sub(lambda found: found[1] or " ", text).split()))

    def type_text(self, node: Optional[Node]) -> str:
        """A type without its body."""
        if node is None:
            return ""
        body = node.child_by_field_name("body")
        return self.text(node.start_byte, node.end_byte if body is None else body.start_byte)

    def whole(self, node: Node) -> str:
        return self.text(node.start_byte, node.end_byte).rstrip("; ")

    def head(self, node: Node, declarator: Node) -> str:
        """What is before the first name of a declaration, without the body of a type."""
        start, parts = node.start_byte, []
        type_node = node.child_by_field_name("type")
        if type_node is not None and type_node.child_by_field_name("body") is not None:
            parts = [self.text(start, type_node.start_byte), self.type_text(type_node)]
            start = type_node.end_byte
        return " ".join(part for part in (*parts, self.text(start, declarator.start_byte)) if part)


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


def _symbol(node: Node, name: str, kind: str, signature: str, **more: Any) -> Dict[str, Any]:
    line, end = node.start_point[0] + 1, node.end_point[0] + 1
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
    signature: str,
) -> Dict[str, Any]:
    name = node_text(name_node)
    if name_node.type == "operator_cast":
        name = name.split("(", 1)[0].strip()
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
    if name.startswith("~"):
        kind = "destructor"
    elif owner is not None and name == owner:
        kind = "constructor"
    else:
        kind = "function" if owner is None else "method"
    more: Dict[str, Any] = {"is_template": bool(scope.template)}
    if kind == "constructor" or node.type != "function_definition":
        more[SECONDARY_KEY] = True
    symbol = _symbol(
        node, scope.full(*qualifiers, name), kind, f"{scope.template}{signature}", **more
    )
    type_node = node.child_by_field_name("type")
    if type_node is not None and type_node.child_by_field_name("body") is not None:
        # A class that the grammar could not read to its end is a type for what follows it.
        symbol["line"] = declarator.start_point[0] + 1
        symbol["span"] = (symbol["line"], symbol["span"][1])
    return symbol


def _without_arguments(name: str) -> str:
    return name.split("<", 1)[0].rsplit("::", 1)[-1].strip()


def _type(node: Node, scope: _Scope, source: _Source) -> Iterator[Dict[str, Any]]:
    """A class, struct, union or enum, and the values of an enum."""
    name_node = node.child_by_field_name("name")
    body = node.child_by_field_name("body")
    if name_node is None or (body is None and not scope.alone):
        return
    name = source.whole(name_node)  # ``Foo<A, B>`` can have several lines and comments.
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
        source.whole(base)
        for child in node.children
        if child.type == "base_class_clause"
        for base in child.named_children
        if base.type in ("type_identifier", "qualified_identifier")
    ]
    kind = _TYPES[node.type]
    signature = f"{scope.template}{kind} {name}" + (
        f" : {_shortened(', '.join(bases))}" if bases else ""
    )
    more["is_template"] = bool(scope.template)
    yield _symbol(node, scope.full(name), kind, signature, **more)


def _alias(
    node: Node, name_node: Node, scope: _Scope, kind: str, type_text: str, signature: str
) -> Dict[str, Any]:
    name = node_text(name_node)
    # ``typedef struct Foo Foo;`` and ``using Foo = Bar::Foo;`` lead to the type of that name.
    more = {SECONDARY_KEY: True} if name in re.findall(r"\w+", type_text) else {}
    return _symbol(node, scope.full(name), kind, signature, **more)


def _swallowed(body: Node) -> List[Node]:
    """The definitions in a body that cannot be one of a function.

    The grammar takes a class for a function if it cannot read its first line, and ends a
    function too late if it loses its place in it. No function has others in it, or templates.
    """
    inside, found, types = list(body.named_children), [], []
    for child in inside:
        if child.type.startswith("preproc_"):
            inside.extend(child.named_children)
        elif child.type in ("namespace_definition", "template_declaration"):
            found.append(child)
        elif child.type == "function_definition":
            # ``FOR_EACH(a, b) {}`` is none.
            if child.child_by_field_name("type") is not None or any(
                part.type in ("explicit_function_specifier", "field_initializer_list", "virtual")
                for part in child.children
            ):
                found.append(child)
        elif child.type in _TYPES or child.type == "enum_specifier":
            types.append(child)
    return sorted(found + types, key=lambda child: child.start_byte) if found else []


def _members(
    node: Node, scope: _Scope, namespaces: Set[str], variables: bool, source: _Source
) -> Iterator[Dict[str, Any]]:
    """The functions, fields and variables of one declaration."""
    declarators = node.children_by_field_name("declarator")
    type_node = node.child_by_field_name("type")
    bodied = type_node is not None and type_node.child_by_field_name("body") is not None
    head = source.head(node, declarators[0]) if len(declarators) > 1 - bodied else ""
    for number, declarator in enumerate(declarators):
        name_node, function = declared_name(declarator)
        if name_node is None or name_node.is_missing:
            continue
        shown = declarator
        if declarator.type == "init_declarator":
            shown = declarator.child_by_field_name("declarator") or declarator
        if number or bodied:
            signature = f"{head} {source.text(shown.start_byte, shown.end_byte)}"
        else:
            signature = source.text(node.start_byte, shown.end_byte)
        if function:
            yield _function(node, declarator, name_node, scope, namespaces, signature)
        elif node.type != "function_definition" and (scope.owner is not None or variables):
            name = scope.full(node_text(name_node))
            if scope.owner is None:
                yield _symbol(node, name, "variable", signature)
            else:
                yield _symbol(node, name, "field", signature, **{SECONDARY_KEY: True})


def declarations(root: Node, *, variables: bool = False) -> List[Dict[str, Any]]:
    """Every symbol outside function bodies, in the order of the file.

    ``variables``: also those outside classes, which the C plugin finds in a header.
    """
    found: List[Dict[str, Any]] = []
    source = _Source(root)
    namespaces: Set[str] = set()  # ``a::run() {}`` is a method, unless ``a`` is one of them.
    pending: List[Tuple[Node, _Scope]] = [(root, _Scope())]
    while pending:
        node, scope = pending.pop()
        kind, inside = node.type, node.named_children
        name_node, type_node = node.child_by_field_name("name"), node.child_by_field_name("type")
        body = node.child_by_field_name("body")
        if kind == "compound_statement":
            inside = _swallowed(node)
        elif kind in ("alias_declaration", "concept_definition", "initializer_list"):
            inside = []
            if kind == "concept_definition" and name_node is not None:
                signature = scope.template + source.whole(node)
                found.append(_symbol(node, scope.full(node_text(name_node)), "concept", signature))
            if kind == "alias_declaration" and name_node is not None:
                text = source.type_text(type_node)
                signature = scope.template + source.whole(node)
                found.append(_alias(node, name_node, scope, "type_alias", text, signature))
        elif kind == "template_declaration":
            parameters = node.child_by_field_name("parameters")
            text = source.whole(parameters) if parameters is not None else "<>"
            scope = scope._replace(template=f"template{text} ")
        elif kind == "namespace_definition":
            inside = [] if body is None else body.named_children
            if name_node is not None:
                name = node_text(name_node)
                found.append(_symbol(node, name, "namespace", f"namespace {name}"))
                namespaces.update(name.split("::"))
                scope = scope.inside(name)
        elif kind in _TYPES or kind == "enum_specifier":
            found.extend(_type(node, scope, source))
            inside = [] if body is None or kind == "enum_specifier" else body.named_children
            if name_node is None:
                scope = _Scope(scope.prefix, scope.owner or "")
            else:
                name = source.whole(name_node)
                scope = scope.inside(name, _without_arguments(name))
        elif kind == "type_definition":
            text, signature = source.type_text(type_node), source.whole(node)
            for declarator in node.children_by_field_name("declarator"):
                alias, _ = declared_name(declarator)
                if alias is not None:
                    found.append(_alias(node, alias, scope, "typedef", text, signature))
            inside = [] if type_node is None else [type_node]
            scope = scope._replace(alone=False)
        elif kind in ("declaration", "field_declaration", "function_definition"):
            found.extend(_members(node, scope, namespaces, variables, source))
            inside = [part for part in (type_node, body) if part is not None]
            alone = node.child_by_field_name("declarator") is None
            bodied = type_node is not None and type_node.child_by_field_name("body") is not None
            scope = scope._replace(alone=alone, template=scope.template if bodied else "")
        elif kind == "friend_declaration":
            # It names something declared elsewhere, unless it has a body.
            inside = [child for child in inside if child.type == "function_definition"]
            scope = scope._replace(owner=None)
        pending.extend((child, scope) for child in reversed(inside))
    return found
