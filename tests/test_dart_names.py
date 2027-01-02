"""Dart declarations are found by name, also in large generated files (#232)."""

from __future__ import annotations

import importlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mcp_server.plugins import dart_plugin
from mcp_server.plugins.dart_plugin.declarations import declarations
from mcp_server.plugins.dart_plugin.plugin import Plugin
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
from tests.test_declared_symbol_names import PADDING, _server

SHAPES = """\
library shapes;
import 'dart:async';

/// A word in a comment: class Ghost { void ghost() {} }
typedef Sizes<T> = Map<String, List<T>>;
typedef int Compare(int a, int b);

@immutable
abstract class Shape<T extends Object?> extends Base<Map<String, T>> with Mixed {
  final int width, height = 2;
  static const String? label = 'class Spoken { void spoken() {} }';
  late final Map<String, List<int>> cache;

  Shape(this.width);
  const Shape.square(int side) : width = side;
  factory Shape.parse(String text) => throw called(text);

  Future<List<Map<String, int>>>? load({required int Function(String) read}) async {
    final local = 1;
    int helper(int a) => a;
    if (local > 1) { called(helper(local)); }
    return null;
  }

  int? get area => null;
  set scale(double value) {}
  bool operator ==(Object other) => true;
  int operator [](int index) => 1;
  (int, String) pair() => (1, '${called({'a': "it's"})}');
  void Function(int)? callback;
}

final class Closed {}
base class Based {}
sealed class Sealed {}
interface class Facing {}
mixin class Both {}
mixin Glow<T> on Shape<T> { void shine() {} }
class Applied = Based with Both;
enum Mode { on, off; const Mode(); bool get active => this == on; }
extension Words on String { bool isWord() => true; }
extension on int { int twice() => this * 2; }
extension type Id(int value) { Id.zero() : this(0); int next() => value + 1; }
class Panel extends StatelessWidget { Widget build(BuildContext context) => Text(''); }
class PanelState extends State<Panel> { void dispose() {} }

Future<Map<String, List<int>>> gather(
  void Function() done,
) async => {};
int? maybe() => null;
int get total => 1;
const limit = 3;
late String title;
/* class Hidden {} */
"""

NEWER = """\
sealed class Event;
final class Started extends Event;
class const Point.at(final int x, {final int y = 0}) extends Event;
mixin Quiet;
void after() {}
"""

FILES = {
    "shapes.dart": SHAPES,
    "newer.dart": NEWER,
    # Before the other files in the order of paths.
    "a_client.dart": "class Client { Client() {} int gather() => 1; int Closed = 1; }\n"
    "void setUp() { void maybe() {} void isWord() {} }\n",
}

#: The size of generated protocol files. Each class took longer than the one before.
GENERATED = {
    "generated.dart": "".join(
        f"class Message{n} {{\n  final int id{n};\n  final String name;\n"
        f"  Message{n}(this.id{n}, this.name);\n  String describe{n}() {{\n"
        "    return name;\n  }\n}\n\n"
        for n in range(4000)
    ),
}


@pytest.fixture
def server(tmp_path, monkeypatch, request):
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    yield from _server(tmp_path, {**PADDING, **FILES, **getattr(request, "param", {})})


@pytest.mark.parametrize("server", [GENERATED], indirect=True, ids=["generated"])
def test_a_dart_project_is_indexed_and_its_names_are_found(server):
    result = server.sync()
    assert result.action == "full_index", result.error
    assert result.readiness["coverage"] == {"state": "complete"}

    expected = {
        "Sizes": ("typedef", "shapes.dart", 5),
        "Compare": ("typedef", "shapes.dart", 6),
        "Shape": ("abstract_class", "shapes.dart", 9),
        "height": ("property", "shapes.dart", 10),
        "label": ("property", "shapes.dart", 11),
        "cache": ("property", "shapes.dart", 12),
        "Shape.Shape": ("constructor", "shapes.dart", 14),
        "square": ("constructor", "shapes.dart", 15),
        "parse": ("constructor", "shapes.dart", 16),
        "load": ("method", "shapes.dart", 18),
        "Shape.load": ("method", "shapes.dart", 18),
        "helper": ("local_function", "shapes.dart", 20),
        "area": ("getter", "shapes.dart", 25),
        "scale": ("setter", "shapes.dart", 26),
        "==": ("operator", "shapes.dart", 27),
        "Shape.[]": ("operator", "shapes.dart", 28),
        "pair": ("method", "shapes.dart", 29),
        "callback": ("property", "shapes.dart", 30),
        "Closed": ("class", "shapes.dart", 33),
        "Based": ("class", "shapes.dart", 34),
        "Sealed": ("class", "shapes.dart", 35),
        "Facing": ("class", "shapes.dart", 36),
        "Both": ("class", "shapes.dart", 37),
        "Glow": ("mixin", "shapes.dart", 38),
        "shine": ("method", "shapes.dart", 38),
        "Applied": ("class", "shapes.dart", 39),
        "Mode": ("enum", "shapes.dart", 40),
        "active": ("getter", "shapes.dart", 40),
        "Words": ("extension", "shapes.dart", 41),
        "isWord": ("method", "shapes.dart", 41),
        "twice": ("method", "shapes.dart", 42),
        "Id": ("extension_type", "shapes.dart", 43),
        "zero": ("constructor", "shapes.dart", 43),
        "Panel": ("widget", "shapes.dart", 44),
        "build": ("build_method", "shapes.dart", 44),
        "PanelState": ("state", "shapes.dart", 45),
        "dispose": ("lifecycle_method", "shapes.dart", 45),
        "gather": ("function", "shapes.dart", 47),
        "maybe": ("function", "shapes.dart", 50),
        "total": ("getter", "shapes.dart", 51),
        "limit": ("constant", "shapes.dart", 52),
        "title": ("variable", "shapes.dart", 53),
        "Started": ("class", "newer.dart", 2),
        "Point": ("class", "newer.dart", 3),
        "Quiet": ("mixin", "newer.dart", 4),
        "after": ("function", "newer.dart", 5),
        "Client": ("class", "a_client.dart", 1),
        "Message3999": ("class", "generated.dart", 3999 * 9 + 1),
        "describe3999": ("method", "generated.dart", 3999 * 9 + 5),
    }
    found = {name: server.call("symbol_lookup", symbol=name) for name in expected}
    assert {
        name: (answer.get("kind"), Path(answer.get("defined_in", "")).name, answer.get("line"))
        for name, answer in found.items()
    } == expected
    assert found["load"]["signature"] == (
        "Future<List<Map<String, int>>>? load({required int Function(String) read})"
    )
    for name in ("Ghost", "ghost", "Spoken", "spoken", "Hidden", "called", "if", "local"):
        assert server.call("symbol_lookup", symbol=name)["result"] == "not_found", name


def test_old_index_gets_the_dart_names_with_the_next_sync(server, monkeypatch):
    assert server.sync().action == "full_index"
    names = [name for name in FILES if name.endswith(".dart")]
    declared = {name: server.symbols(name) for name in names}
    with closing(sqlite3.connect(server.info().index_path)) as conn, conn:
        dart = "file_id IN (SELECT id FROM files WHERE language = 'dart')"
        conn.execute("UPDATE files SET metadata = '{}' WHERE language = 'dart'")
        # Two of the files have no symbol left.
        conn.execute(f"DELETE FROM symbols WHERE {dart} AND name != 'Shape'")
    answer = server.call("symbol_lookup", symbol="gather")
    assert answer["result"] == "not_found"
    assert answer["coverage"]["old_name_file_count"] == len(names)

    parsed = []
    index_file = SandboxedPlugin.indexFile

    def record(self, path, content):
        parsed.append(Path(path).name)
        return index_file(self, path, content)

    monkeypatch.setattr(SandboxedPlugin, "indexFile", record)
    result = server.sync()
    assert result.action == "incremental_update", result.error
    assert sorted(parsed) == sorted(Path(name).name for name in names)
    assert result.readiness["coverage"] == {"state": "complete"}
    assert {name: server.symbols(name) for name in names} == declared
    assert server.sync().action == "up_to_date"


@pytest.mark.parametrize(
    "source, names",
    [
        # The parser takes ``String`` or ``void`` for the missing name.
        ("class\nString foo() => '';\nclass B {}\n", [("B", 3)]),
        ("class\nvoid foo() {}\nclass B {}\n", [("B", 3)]),
        ("void f() {\n  expect(a,\n}\n", [("f", 1)]),
        ("class A {\n  void f( {\n  }\n}\nclass B {\n  int g() => 1;\n}\n", ["A", "B", "B.g"]),
        ("class A {\n  void f() { x = ; }\n  int g() => 1;\n}\n", ["A", "A.f", "A.g"]),
        ("class A {\r\n  // class B;\r\n  int f() => 1;\r\n}\r\n", ["A", "A.f"]),
        ('const a = "\0";\nvoid f() {}\n', ["a", "f"]),
        ("class A { void f() { g() { void h() {} } } }\n", ["A", "A.f", "A.f.g", "A.f.h"]),
        ("class A { call() {} A.new(); new(); new named(); }\n", ["A", "A.call", "A.named"]),
        ("void f(mixin) { for (var extension in mixin) {} x = mixin; }\nvoid g() {}\n", ["f", "g"]),
        ("const s = '''\nclass A;\n''';\nclass B;\nclass C {}\n", ["s", "B", "C"]),
        ("class A extends B<(int, int)> { A() : super((1, 2)); }\n", ["A", "A.A"]),
    ],
)
def test_unfinished_and_odd_dart(source, names):
    symbols = declarations(source, "a.dart")
    if isinstance(names[0], tuple):
        assert [(symbol.symbol, symbol.start_line) for symbol in symbols] == names
    else:
        found = {symbol.symbol for symbol in symbols}
        assert set(names) <= found
        leaves = {name.rsplit(".", 1)[-1] for name in found}
        assert not leaves & {"String", "as", "in", "new", "x", "super", "if", ""}


@pytest.mark.parametrize(
    "source, expected",
    [
        # The name of a constructor, not of the one after ``=``.
        (
            "class A { factory A() = D<int>.foo; factory A.b() = p.D.foo;\n"
            "  const factory A.c() = D<T>._; }",
            ["class A", "constructor A.A", "constructor A.b", "constructor A.c"],
        ),
        (
            "class A { external int a; external P<B> b; }",
            ["class A", "property A.a", "property A.b"],
        ),
        # Dart 3.13. ``factory`` is also a name.
        (
            "class A { const new b(); factory(int z) => B(); const factory c() = B; }\n"
            "class B extends A;\nclass const C.d(int x) { int e() => factory(1); }",
            ["class A", "constructor A.b", "constructor A.A", "constructor A.c"]
            + ["class B", "class C", "method C.e"],
        ),
        ("class A { A factory(int a) => b; }", ["class A", "method A.factory"]),
        (
            "class A extends State<B> { initState() {} build(c) => 1; f() {} }",
            ["state A", "lifecycle_method A.initState", "build_method A.build", "method A.f"],
        ),
        # Code in a text: no types, and the texts in it do not end it.
        (
            "f(w) {\n  return '${w('class Foo')}';\n}\nvoid g() {}\nclass A;\n",
            ["function f", "function g", "class A"],
        ),
        ("f() => '${{1: \"}\"}} class B';\nclass A;\n", ["function f", "class A"]),
        # Comments nest.
        (
            "/* a /* ' */ class Foo */\nvoid f(int a) {}\nclass A;\n",
            ["function f", "class A"],
        ),
        ("var a = 'class Foo ';\nclass A {\n  void f( {\n}\n", ["variable a", "class A"]),
        ("var a = '${b;\nclass A;\nvoid f() {}\n", ["variable a", "class A", "function f"]),
        # Keywords that the parser takes for a name in unfinished code.
        ("class A {}\nfor()", ["class A"]),
        ("class A {}\ns this", ["class A"]),
    ],
)
def test_kinds_and_names(source, expected):
    found = [f"{symbol.symbol_type} {symbol.symbol}" for symbol in declarations(source, "a.dart")]
    assert found == expected


def test_semantic_search_without_the_sandbox_uses_the_same_plugin(monkeypatch):
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "true")
    shard = importlib.reload(dart_plugin).Plugin().indexFile("a.dart", "class A { int f() => 1; }")
    assert [found["symbol"] for found in shard["symbols"]] == ["A", "A.f"]


def test_directives_comments_and_annotations_are_not_in_the_signature():
    source = (
        "import 'a.dart';\n/// Why.\n@A()\nclass B // old\n  extends C {\n"
        "  /// How.\n  @A() static int f() => 1;\n  int g() => 1;\n}"
    )
    symbols = declarations(source, "a.dart")
    assert [(found.signature, found.docstring) for found in symbols] == [
        ("class B extends C", "Why."),
        ("static int f()", "How."),
        ("int g()", None),
    ]
    assert (symbols[0].start_line, symbols[0].end_line) == (4, 9)


def test_the_type_of_a_member_comes_from_its_declaration():
    plugin = Plugin()
    plugin.index("a.dart", "class A { static Future<int> load() async => 1; final name = ''; }")
    assert plugin.resolve_type("load", {}).value == "Future<int>"
    assert plugin.resolve_type("name", {}).value is None
