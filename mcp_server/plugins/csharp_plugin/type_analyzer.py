"""Type system analysis for C# code with generics support."""

import logging
import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"

#: Combining marks, connectors and format characters: C# allows them in a name after the
#: first character, but ``\w`` lacks them. C# names have no characters beyond U+FFFF.
_NAME_MARKS = "".join(
    char
    for char in map(chr, range(0x300, 0x10000))
    if unicodedata.category(char) in ("Mn", "Mc", "Pc", "Cf")
)
_ANY_NAME = rf"[^\W\d][\w{_NAME_MARKS}]*"
_NAMES = re.compile(_ANY_NAME)

#: The head of a type without base types.
_TYPE_HEAD = re.compile(
    rf"(?<!@)\b(?:class|interface|struct|enum|record)\s+(?P<name>{_ANY_NAME})\s*[{{;]"
)
#: The word before the name in a type declaration. ``@class`` is an ordinary name.
_TYPE_KEYWORD = re.compile(r"(?<!@)\b(?:class|interface|struct|enum|record)\s+\Z")
#: The same where code uses a name that was declared elsewhere, or names a namespace.
_USE_KEYWORD = re.compile(
    r"(?<!@)\b(?:as|await|case|else|goto|is|namespace|new|not|operator|return|throw|using)\s+\Z"
)

#: What the patterns below allow before a name, and how much text around a name is searched.
_TYPE_TEXT = re.compile(r"[\w\[\]<>,\s]*")
_REACH_BEFORE = 300
_REACH_AFTER = 5000


@dataclass
class _Declaration:
    """Where a pattern matched, and its named groups."""

    content: str
    start: int
    name_start: int
    end: int
    name_line: int
    groups: Dict[str, Optional[str]]

    def group(self, name: str) -> str:
        return self.groups.get(name) or ""

    @property
    def text(self) -> str:
        return self.content[self.start : self.end].strip()

    @property
    def before_name(self) -> str:
        """The matched text before the name, and the character before the match."""
        return self.content[max(self.start - 1, 0) : self.name_start]


def _names_a_type(found: _Declaration) -> bool:
    """True if a property match is the head of a type: ``class Foo {`` or ``: IBar, IFoo {``."""
    before = found.before_name
    in_list = found.group("accessors").startswith("{") and before.rstrip().endswith((",", ":"))
    return in_list or _TYPE_KEYWORD.search(before) is not None


def _uses_a_name(found: _Declaration) -> bool:
    """True if the match is a statement: ``return Foo();``, ``Foo();`` or ``Foo = 1;``."""
    before = found.before_name
    # Without a type only ``int?   Foo`` and ``int*   Foo`` are declarations.
    return not before[1:].strip() and before[0] not in "?*" or bool(_USE_KEYWORD.search(before))


def _declarations(
    before: str, after: str, content: str, skip: Callable[[_Declaration], bool] = lambda _: False
) -> Iterator[_Declaration]:
    """Each name with a match of the patterns ``before`` and ``after`` it, except ``skip``.

    English names first. Names with other letters are searched on their own, because one match
    can cover several declarations, such as ``class Foo { int A { get; }`` in the search for
    properties. In one search the names of one kind would hide some of the other kind.
    """
    flags = re.VERBOSE | re.MULTILINE
    plain = after.replace("ANY", _NAME).replace("VALUE", r"(?P<value>=\s*[^;]+);")
    seen, line = 0, 1
    for match in re.finditer(f"{before}(?P<name>{_NAME}){plain}", content, flags):
        line += content.count("\n", seen, seen := match.start("name"))
        found = _Declaration(content, match.start(), seen, match.end(), line, match.groupdict())
        if not skip(found):
            yield found
    if not content.isascii():
        yield from _wide_declarations(before, after, content, skip)


def _wide_declarations(
    before: str, after: str, content: str, skip: Callable[[_Declaration], bool]
) -> Iterator[_Declaration]:
    """The names with letters outside ASCII (Consiliency/Code-Index-MCP#218).

    The patterns can take very long on text without a match, such as a table of numbers. So
    they only see a limited piece of text around each name, and never go back in the second.
    """
    flags = re.VERBOSE | re.MULTILINE
    head = re.compile(rf"{before}\Z", flags)
    after = after.replace("ANY", _ANY_NAME).replace("VALUE", "(?P<value>=)")
    tail = re.compile(after.replace(r"\s*", r"\s*+").replace("]+", "]++"), flags)
    position, seen, line = 0, 0, 1
    for name in _NAMES.finditer(content):
        start, end = name.span()
        if start <= position or name.group().isascii() or not content[start - 1].isspace():
            continue
        rest = tail.match(content, end, end + _REACH_AFTER)
        if rest is None:
            continue
        text = content[max(position, start - _REACH_BEFORE) : start]
        reach = _TYPE_TEXT.match(text[::-1])
        first = head.search(content, start - (reach.end() if reach else 0), start)
        if first is None:
            continue
        end = rest.end()
        if rest.groupdict().get("value"):
            end = content.find(";", end) + 1
            if not end:
                continue
        line += content.count("\n", seen, seen := start)
        groups = {**first.groupdict(), "name": name.group(), **rest.groupdict()}
        found = _Declaration(content, first.start(), start, end, line, groups)
        if _uses_a_name(found) or skip(found):
            position = name.end()
            continue
        yield found
        position = end


class _TypeEnds:
    """Finds the end lines of types, with one pass over the text for all of them."""

    def __init__(self, content: str):
        self._content = content
        self._totals: Dict[int, int] = {}  # line -> open braces after it
        self._lines: Dict[int, List[int]] = {}  # open braces -> lines after which they are open
        total = 0
        for number, line in enumerate(content.split("\n"), 1):
            if "{" in line:
                total += line.count("{") - line.count("}")
                self._totals[number] = total
                self._lines.setdefault(total, []).append(number)

    def find(self, start: int, start_line: int) -> int:
        """The line of the matching brace or semicolon; ``start_line`` if none is found."""
        content = self._content
        brace = content.find("{", start)
        opening = len(content) if brace < 0 else max(content.rfind("\n", start, brace) + 1, start)
        semicolon = content.find(";", start, opening)
        if semicolon >= 0:
            return start_line + content.count("\n", start, semicolon)
        if brace < 0:
            return start_line
        line = start_line + content.count("\n", start, brace)
        end = content.find("\n", brace)
        end = len(content) if end < 0 else end
        opened = content.count("{", opening, end) - content.count("}", opening, end)
        if not opened:
            return line
        lines = self._lines.get(self._totals[line] - opened, [])
        later = bisect_right(lines, line)
        return lines[later] if later < len(lines) else start_line


@dataclass
class GenericConstraint:
    """Represents a generic type constraint."""

    parameter: str
    constraint_type: str  # 'class', 'struct', 'new()', 'interface', 'base_class'
    constraint_value: Optional[str] = None


@dataclass
class GenericParameter:
    """Represents a generic type parameter."""

    name: str
    constraints: List[GenericConstraint]
    variance: Optional[str] = None  # 'in', 'out', or None


@dataclass
class TypeInfo:
    """Represents information about a C# type."""

    name: str
    kind: str  # 'class', 'interface', 'struct', 'enum', 'delegate', 'record'
    namespace: Optional[str]
    modifiers: List[str]  # 'public', 'private', 'static', 'abstract', etc.
    generic_parameters: List[GenericParameter]
    base_type: Optional[str]
    implemented_interfaces: List[str]
    line: int
    end_line: int
    signature: str


@dataclass
class MethodInfo:
    """Represents information about a C# method."""

    name: str
    return_type: str
    parameters: List[Dict[str, str]]
    modifiers: List[str]
    generic_parameters: List[GenericParameter]
    is_async: bool
    line: int
    signature: str


@dataclass
class PropertyInfo:
    """Represents information about a C# property."""

    name: str
    type: str
    modifiers: List[str]
    has_getter: bool
    has_setter: bool
    is_auto_property: bool
    line: int
    signature: str


class TypeAnalyzer:
    """Analyzes C# type system including generics, inheritance, and members."""

    def __init__(self):
        """Initialize the type analyzer."""
        self.type_cache: Dict[str, TypeInfo] = {}
        self.method_cache: Dict[str, List[MethodInfo]] = {}
        self.property_cache: Dict[str, List[PropertyInfo]] = {}

    def analyze_types(self, content: str, file_path: str) -> Dict[str, Any]:
        """Analyze all types in the given C# content.

        Args:
            content: C# source code content
            file_path: Path to the source file

        Returns:
            Dictionary containing type analysis results
        """
        analysis = {
            "file_path": file_path,
            "types": [],
            "methods": [],
            "properties": [],
            "fields": [],
            "events": [],
            "generic_types": [],
            "async_patterns": [],
            "linq_queries": [],
        }

        try:
            # Analyze type declarations
            analysis["types"] = self._extract_types(content)

            # Analyze methods
            analysis["methods"] = self._extract_methods(content)

            # Analyze properties
            analysis["properties"] = self._extract_properties(content)

            # Analyze fields
            analysis["fields"] = self._extract_fields(content)

            # Analyze events
            analysis["events"] = self._extract_events(content)

            # Find generic types
            analysis["generic_types"] = self._find_generic_types(content)

            # Find async patterns
            analysis["async_patterns"] = self._find_async_patterns(content)

            # Find LINQ queries
            analysis["linq_queries"] = self._find_linq_queries(content)

            # Cache the results
            for type_info in analysis["types"]:
                self.type_cache[f"{file_path}:{type_info['name']}"] = type_info

        except Exception as e:
            logger.error(f"Error analyzing types in {file_path}: {e}")

        return analysis

    def _extract_types(self, content: str) -> List[Dict[str, Any]]:
        """Extract type declarations with generic support."""
        types = []

        # Enhanced pattern for type declarations including generics
        before = r"""
            (?P<modifiers>(?:public|private|protected|internal|static|abstract|sealed|partial|readonly|unsafe)\s+)*
            (?P<kind>class|interface|struct|enum|delegate|record)\s+
        """
        after = r"""
            \s*
            (?P<generics><[^>]+>)?\s*
            (?P<inheritance>:\s*[^{;]+)?\s*
            (?P<constraints>where\s+[^{;]+)?\s*
            [{;]
        """

        matches = list(_declarations(before, after, content))
        # A comment such as ``this class reads: ...`` can cover the head of the type below it.
        known = {match.name_start for match in matches}
        for head in _TYPE_HEAD.finditer(content):
            if head.start("name") not in known:
                name_line = content.count("\n", 0, head.start("name")) + 1
                groups = {"kind": head.group().split()[0], "name": head.group("name")}
                matches.append(
                    _Declaration(
                        content, head.start(), head.start("name"), head.end(), name_line, groups
                    )
                )

        ends = _TypeEnds(content)
        for match in matches:
            line_number = match.name_line - content.count("\n", match.start, match.name_start)

            modifiers = []
            if match.group("modifiers"):
                modifiers = [m.strip() for m in match.group("modifiers").split() if m.strip()]

            generic_params = []
            if match.group("generics"):
                generic_params = self._parse_generic_parameters(
                    match.group("generics"), match.group("constraints")
                )

            base_type = None
            interfaces = []
            if match.group("inheritance"):
                inheritance_parts = match.group("inheritance")[1:].strip().split(",")
                if inheritance_parts:
                    # First part is base class for classes, all parts are interfaces for interfaces
                    kind = match.group("kind")
                    if kind == "class" and inheritance_parts:
                        # Check if first part looks like an interface (starts with I)
                        first_part = inheritance_parts[0].strip()
                        if (
                            first_part.startswith("I")
                            and len(first_part) > 1
                            and first_part[1].isupper()
                        ):
                            interfaces = [p.strip() for p in inheritance_parts]
                        else:
                            base_type = first_part
                            interfaces = [p.strip() for p in inheritance_parts[1:]]
                    else:
                        interfaces = [p.strip() for p in inheritance_parts]

            type_info = {
                "name": match.group("name"),
                "kind": match.group("kind"),
                "modifiers": modifiers,
                "generic_parameters": generic_params,
                "base_type": base_type,
                "implemented_interfaces": interfaces,
                "line": line_number,
                "end_line": ends.find(match.start, line_number),
                "signature": match.text,
                "is_generic": len(generic_params) > 0,
            }

            types.append(type_info)

        return types

    def _parse_generic_parameters(
        self, generics_str: str, constraints_str: Optional[str]
    ) -> List[Dict[str, Any]]:
        """Parse generic parameters and their constraints."""
        if not generics_str:
            return []

        # Remove < > brackets
        generics_content = generics_str.strip("<>")

        # Parse parameters
        param_parts = [p.strip() for p in generics_content.split(",")]
        parameters = []

        for param in param_parts:
            # Handle variance (in/out)
            variance = None
            if param.startswith("in "):
                variance = "in"
                param = param[3:].strip()
            elif param.startswith("out "):
                variance = "out"
                param = param[4:].strip()

            param_info = {"name": param, "variance": variance, "constraints": []}

            # Parse constraints if present
            if constraints_str:
                param_constraints = self._parse_constraints(param, constraints_str)
                param_info["constraints"] = param_constraints

            parameters.append(param_info)

        return parameters

    def _parse_constraints(self, param_name: str, constraints_str: str) -> List[Dict[str, Any]]:
        """Parse where constraints for a generic parameter."""
        constraints = []

        # Find constraints for this parameter
        pattern = rf"where\s+{re.escape(param_name)}\s*:\s*([^,{{;]+)"
        match = re.search(pattern, constraints_str)

        if match:
            constraint_parts = [c.strip() for c in match.group(1).split(",")]

            for constraint in constraint_parts:
                constraint = constraint.strip()

                if constraint == "class":
                    constraints.append({"type": "class", "value": None})
                elif constraint == "struct":
                    constraints.append({"type": "struct", "value": None})
                elif constraint == "new()":
                    constraints.append({"type": "new()", "value": None})
                elif constraint == "notnull":
                    constraints.append({"type": "notnull", "value": None})
                elif constraint == "unmanaged":
                    constraints.append({"type": "unmanaged", "value": None})
                else:
                    # Type constraint (interface or base class)
                    constraints.append({"type": "type", "value": constraint})

        return constraints

    def _extract_methods(self, content: str) -> List[Dict[str, Any]]:
        """Extract method declarations including async methods."""
        methods = []

        # Pattern for method declarations
        before = r"""
            (?P<modifiers>(?:public|private|protected|internal|static|virtual|override|abstract|sealed|async|extern|unsafe)\s+)*
            (?P<return_type>[\w\[\]<>,\s]+?)\s+
        """
        after = r"""
            \s*
            (?P<generics><[^>]+>)?\s*
            \((?P<parameters>[^)]*)\)\s*
            (?P<constraints>where\s+[^{;]+)?\s*
            [{;]
        """

        for match in _declarations(before, after, content):
            modifiers = []
            if match.group("modifiers"):
                modifiers = [m.strip() for m in match.group("modifiers").split() if m.strip()]

            is_async = "async" in modifiers
            return_type = match.group("return_type").strip()

            # Parse parameters
            parameters = self._parse_method_parameters(match.group("parameters") or "")

            # Parse generic parameters
            generic_params = []
            if match.group("generics"):
                generic_params = self._parse_generic_parameters(
                    match.group("generics"), match.group("constraints")
                )

            line_number = match.name_line
            if match.before_name.split() == ["=>"]:
                # A call in ``int Foo() =>``, new line, ``Foo(1);``. Point to the declaration.
                line_number -= content.count("\n", match.start, match.name_start)

            method_info = {
                "name": match.group("name"),
                "return_type": return_type,
                "parameters": parameters,
                "modifiers": modifiers,
                "generic_parameters": generic_params,
                "is_async": is_async,
                "line": line_number,
                "signature": match.text,
            }

            methods.append(method_info)

        return methods

    def _parse_method_parameters(self, params_str: str) -> List[Dict[str, str]]:
        """Parse method parameters."""
        if not params_str.strip():
            return []

        parameters = []
        param_parts = []
        paren_count = 0
        bracket_count = 0
        current_param = ""

        # Handle nested generics in parameters
        for char in params_str:
            if char == "<":
                bracket_count += 1
            elif char == ">":
                bracket_count -= 1
            elif char == "(":
                paren_count += 1
            elif char == ")":
                paren_count -= 1
            elif char == "," and bracket_count == 0 and paren_count == 0:
                param_parts.append(current_param.strip())
                current_param = ""
                continue

            current_param += char

        if current_param.strip():
            param_parts.append(current_param.strip())

        for param in param_parts:
            param = param.strip()
            if not param:
                continue

            # Parse parameter attributes, modifiers, type, and name
            parts = param.split()
            param_info = {
                "full": param,
                "modifiers": [],
                "type": "",
                "name": "",
                "default_value": None,
            }

            # Check for default value
            if "=" in param:
                param_part, default_part = param.split("=", 1)
                param_info["default_value"] = default_part.strip()
                param = param_part.strip()
                parts = param.split()

            # Extract modifiers (ref, out, in, params)
            i = 0
            while i < len(parts):
                if parts[i] in ["ref", "out", "in", "params"]:
                    param_info["modifiers"].append(parts[i])
                    i += 1
                else:
                    break

            # Remaining parts are type and name
            if i < len(parts):
                if len(parts) - i >= 2:
                    param_info["type"] = " ".join(parts[i:-1])
                    param_info["name"] = parts[-1]
                elif len(parts) - i == 1:
                    # Only type provided (like in delegates)
                    param_info["type"] = parts[i]

            parameters.append(param_info)

        return parameters

    def _extract_properties(self, content: str) -> List[Dict[str, Any]]:
        """Extract property declarations."""
        properties = []

        # Pattern for property declarations
        before = r"""
            (?P<modifiers>(?:public|private|protected|internal|static|virtual|override|abstract|sealed)\s+)*
            (?P<type>[\w\[\]<>,\s]+?)\s+
        """
        after = r"""
            \s*
            (?P<accessors>\{[^}]*\}|=>|;)
        """

        for match in _declarations(before, after, content, skip=_names_a_type):
            modifiers = []
            if match.group("modifiers"):
                modifiers = [m.strip() for m in match.group("modifiers").split() if m.strip()]

            accessors = match.group("accessors")
            has_getter = "get" in accessors or "=>" in accessors
            has_setter = "set" in accessors
            is_auto_property = "{" in accessors and ("get;" in accessors or "set;" in accessors)

            property_info = {
                "name": match.group("name"),
                "type": match.group("type").strip(),
                "modifiers": modifiers,
                "has_getter": has_getter,
                "has_setter": has_setter,
                "is_auto_property": is_auto_property,
                "line": match.name_line,
                "signature": match.text,
            }

            properties.append(property_info)

        return properties

    def _extract_fields(self, content: str) -> List[Dict[str, Any]]:
        """Extract field declarations."""
        fields = []

        # Pattern for field declarations
        before = r"""
            (?P<modifiers>(?:public|private|protected|internal|static|readonly|const|volatile)\s+)*
            (?P<type>[\w\[\]<>,\s]+?)\s+
        """
        after = r"""
            (?P<more>(?:\s*,\s*ANY)*)\s*
            (?:VALUE|;)
        """

        for match in _declarations(before, after, content):
            modifiers = []
            if match.group("modifiers"):
                modifiers = [m.strip() for m in match.group("modifiers").split() if m.strip()]

            # Handle multiple field names
            names = match.group("name") + match.group("more")
            field_names = [name.strip() for name in names.split(",")]

            for field_name in field_names:
                if field_name.isascii() != match.group("name").isascii():
                    continue  # The other search finds it.
                field_info = {
                    "name": field_name,
                    "type": match.group("type").strip(),
                    "modifiers": modifiers,
                    "has_initializer": bool(match.group("value")),
                    "line": match.name_line,
                    "signature": f"{' '.join(modifiers)} {match.group('type').strip()} {field_name};",
                }

                fields.append(field_info)

        return fields

    def _extract_events(self, content: str) -> List[Dict[str, Any]]:
        """Extract event declarations."""
        events = []

        # Pattern for event declarations
        before = r"""
            (?P<modifiers>(?:public|private|protected|internal|static|virtual|override|abstract|sealed)\s+)*
            event\s+
            (?P<type>[\w\[\]<>,\s]+?)\s+
        """
        after = r"""
            \s*
            (?P<accessors>\{[^}]*\}|;)
        """

        for match in _declarations(before, after, content):
            modifiers = []
            if match.group("modifiers"):
                modifiers = [m.strip() for m in match.group("modifiers").split() if m.strip()]

            event_info = {
                "name": match.group("name"),
                "type": match.group("type").strip(),
                "modifiers": modifiers,
                "has_accessors": "{" in match.group("accessors"),
                "line": match.name_line,
                "signature": match.text,
            }

            events.append(event_info)

        return events

    def _find_generic_types(self, content: str) -> List[Dict[str, Any]]:
        """Find usage of generic types in the code."""
        generic_usages = []

        # Pattern for generic type usage
        generic_pattern = r"(?P<type>[A-Za-z_][A-Za-z0-9_]*)<(?P<args>[^>]+)>"

        for match in re.finditer(generic_pattern, content):
            line_number = content[: match.start()].count("\n") + 1

            type_name = match.group("type")
            type_args = [arg.strip() for arg in match.group("args").split(",")]

            generic_usage = {
                "type": type_name,
                "type_arguments": type_args,
                "line": line_number,
                "usage": match.group(0),
            }

            generic_usages.append(generic_usage)

        return generic_usages

    def _find_async_patterns(self, content: str) -> List[Dict[str, Any]]:
        """Find async/await patterns in the code."""
        async_patterns = []

        # Find async method declarations
        async_method_pattern = r"async\s+[\w<>\[\],\s]+\s+[A-Za-z_][A-Za-z0-9_]*\s*\("
        for match in re.finditer(async_method_pattern, content):
            line_number = content[: match.start()].count("\n") + 1
            async_patterns.append(
                {
                    "type": "async_method",
                    "line": line_number,
                    "pattern": match.group(0).strip(),
                }
            )

        # Find await expressions
        await_pattern = r"await\s+[^;]+"
        for match in re.finditer(await_pattern, content):
            line_number = content[: match.start()].count("\n") + 1
            async_patterns.append(
                {
                    "type": "await_expression",
                    "line": line_number,
                    "pattern": match.group(0).strip(),
                }
            )

        # Find Task/Task<T> usage
        task_pattern = r"Task(?:<[^>]+>)?"
        for match in re.finditer(task_pattern, content):
            line_number = content[: match.start()].count("\n") + 1
            async_patterns.append(
                {
                    "type": "task_usage",
                    "line": line_number,
                    "pattern": match.group(0).strip(),
                }
            )

        return async_patterns

    def _find_linq_queries(self, content: str) -> List[Dict[str, Any]]:
        """Find LINQ query patterns in the code."""
        linq_patterns = []

        # Query syntax patterns
        query_patterns = [
            (r"from\s+\w+\s+in\s+[^;]+", "query_syntax"),
            (r"\.Where\s*\([^)]+\)", "method_syntax_where"),
            (r"\.Select\s*\([^)]+\)", "method_syntax_select"),
            (r"\.OrderBy\s*\([^)]+\)", "method_syntax_orderby"),
            (r"\.GroupBy\s*\([^)]+\)", "method_syntax_groupby"),
            (r"\.Join\s*\([^)]+\)", "method_syntax_join"),
            (r"\.Aggregate\s*\([^)]+\)", "method_syntax_aggregate"),
            (r"\.Any\s*\([^)]*\)", "method_syntax_any"),
            (r"\.All\s*\([^)]*\)", "method_syntax_all"),
            (r"\.First(?:OrDefault)?\s*\([^)]*\)", "method_syntax_first"),
            (r"\.Last(?:OrDefault)?\s*\([^)]*\)", "method_syntax_last"),
            (r"\.Single(?:OrDefault)?\s*\([^)]*\)", "method_syntax_single"),
            (r"\.Count\s*\([^)]*\)", "method_syntax_count"),
            (r"\.Sum\s*\([^)]*\)", "method_syntax_sum"),
            (r"\.Average\s*\([^)]*\)", "method_syntax_average"),
            (r"\.Min\s*\([^)]*\)", "method_syntax_min"),
            (r"\.Max\s*\([^)]*\)", "method_syntax_max"),
        ]

        for pattern, pattern_type in query_patterns:
            for match in re.finditer(pattern, content):
                line_number = content[: match.start()].count("\n") + 1
                linq_patterns.append(
                    {
                        "type": pattern_type,
                        "line": line_number,
                        "pattern": match.group(0).strip(),
                    }
                )

        return linq_patterns

    def get_type_info(self, type_name: str, file_path: str) -> Optional[Dict[str, Any]]:
        """Get detailed information about a specific type."""
        cache_key = f"{file_path}:{type_name}"
        return self.type_cache.get(cache_key)

    def is_generic_type(self, type_name: str) -> bool:
        """Check if a type name represents a generic type."""
        return "<" in type_name and ">" in type_name

    def extract_generic_type_info(self, generic_type: str) -> Dict[str, Any]:
        """Extract information from a generic type string."""
        match = re.match(r"(?P<base>[^<]+)<(?P<args>.+)>", generic_type)
        if match:
            base_type = match.group("base").strip()
            args_str = match.group("args")

            # Parse type arguments (handle nested generics)
            type_args = []
            current_arg = ""
            bracket_count = 0

            for char in args_str:
                if char == "<":
                    bracket_count += 1
                elif char == ">":
                    bracket_count -= 1
                elif char == "," and bracket_count == 0:
                    type_args.append(current_arg.strip())
                    current_arg = ""
                    continue

                current_arg += char

            if current_arg.strip():
                type_args.append(current_arg.strip())

            return {
                "base_type": base_type,
                "type_arguments": type_args,
                "arity": len(type_args),
            }

        return {"base_type": generic_type, "type_arguments": [], "arity": 0}
