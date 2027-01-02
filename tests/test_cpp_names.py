"""C++ names in ``.h`` files, unnamed namespaces and ``extern "C"`` are found (#231)."""

from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from mcp_server.plugins.c_plugin.plugin import Plugin as CPlugin
from mcp_server.plugins.cpp_plugin.declarations import is_cpp_header
from mcp_server.plugins.cpp_plugin.plugin import Plugin as CppPlugin
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
from mcp_server.storage.search_readers import GenerationBM25
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.test_declared_symbol_names import PADDING, _server

WIDGET = """\
#pragma once
#define WIDGET_LIMIT 4
WIDGET_NAMESPACE_BEGIN

// class Comment { };
class Engine;
namespace ui::detail {
class WIDGET_API Widget final : public Base {
 public:
  explicit Widget(int size);
  virtual ~Widget() = default;
  virtual const char* title() const = 0;
  WIDGET_API void resize(int w) WIDGET_NOEXCEPT { Engine* local; }
  enum class Mode : unsigned { kOn, kOff };
  struct Options { bool wide = false; };
  friend class Stranger;
 private:
  struct stat info_;
  int width_, height_;
};
template <typename T>
struct Box { T value; };
template <typename T> T clamp(T value) { return value; }
union Bits { int i; float f; };
#if WIDGET_LIMIT > 2
using Alias = Box<int>;
#else
struct Small {};
#endif
}  // namespace ui::detail
extern int widget_count;
"""

SOURCE = """\
#include "widget.h"

namespace {
struct Hidden { int depth; };
enum Shade { kDark };
int helper() { return 1; }
namespace deep {
class Buried {};
}
}  // namespace

extern "C" {
struct c_handle { int fd; };
int c_open(const char* path) { return 0; }
namespace {
void c_hidden() {}
}
#ifdef WIDGET_C
union c_value { int i; };
#endif
}
extern "C" int c_close(int fd) { return fd; }

class Engine {
 public:
  void start();
};
void Engine::start() { struct Inside {}; }
Engine::~Engine() = default;
"""

PLAIN_C = """\
#ifndef PLAIN_H
#define PLAIN_H
#ifdef __cplusplus
extern "C" {
#endif
/* class Foo { public: }; std::string */
#define PLAIN_CAST(x) static_cast<int>(x)
typedef struct plain { int class, new, template; } plain_t;
enum color { RED };
int plain_run(const char *private, int delete);
static inline int plain_add(int a, int b) { return a + b; }
extern const char *namespace;
#ifdef __cplusplus
}
#endif
#endif
"""

FILES = {
    "widget.h": WIDGET,
    "widget.cc": SOURCE,
    "plain.h": PLAIN_C,
    "a_first.h": "struct Hidden;\nclass Buried;\nclass Later;\nnamespace z { class Later; }\n"
    "struct Again { using Later = z::Later; typedef struct Hidden Hidden; };\n",
    "z_last.h": "namespace z {\nclass Later { int Buried; };\n}\n",
}

#: Name: file, kind and line.
EXPECTED = {
    "Widget": ("widget.h", "class", 8),
    "title": ("widget.h", "method", 12),
    "resize": ("widget.h", "method", 13),
    "Mode": ("widget.h", "enum", 14),
    "Options": ("widget.h", "struct", 15),
    "height_": ("widget.h", "field", 19),
    "Box": ("widget.h", "struct", 22),
    "clamp": ("widget.h", "function", 23),
    "Bits": ("widget.h", "union", 24),
    "Alias": ("widget.h", "type_alias", 26),
    "Small": ("widget.h", "struct", 28),
    "ui::detail::Widget": ("widget.h", "class", 8),
    # Found before, when the C grammar read the file.
    "WIDGET_LIMIT": ("widget.h", "macro", 2),
    "widget_count": ("widget.h", "variable", 31),
    # In an unnamed namespace. ``a_first.h`` only announces some of them.
    "Hidden": ("widget.cc", "struct", 4),
    "Shade": ("widget.cc", "enum", 5),
    "helper": ("widget.cc", "function", 6),
    "Buried": ("widget.cc", "class", 8),
    "c_handle": ("widget.cc", "struct", 13),
    "c_open": ("widget.cc", "function", 14),
    "c_hidden": ("widget.cc", "function", 16),
    "c_value": ("widget.cc", "union", 19),
    "c_close": ("widget.cc", "function", 22),
    "Engine": ("widget.cc", "class", 24),
    "start": ("widget.cc", "method", 28),
    "~Engine": ("widget.cc", "destructor", 29),
    "Later": ("z_last.h", "class", 2),
    # A C header keeps its names.
    "plain": ("plain.h", "struct", 8),
    "plain_t": ("plain.h", "typedef", 8),
    "color": ("plain.h", "enum", 9),
    "plain_add": ("plain.h", "function", 11),
    "namespace": ("plain.h", "variable", 12),
}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    yield from _server(tmp_path, {**PADDING, **FILES})


def _languages(server) -> dict[str, str]:
    with closing(sqlite3.connect(server.info().index_path)) as conn:
        rows = conn.execute("SELECT relative_path, language FROM files").fetchall()
    return {path: language for path, language in rows if path not in PADDING}


def _commit(server) -> None:
    subprocess.run(["git", "add", "-A"], cwd=server.repo, check=True)
    subprocess.run(["git", "commit", "-qm", "more"], cwd=server.repo, check=True)


def test_cpp_names_are_found_in_a_real_build(server):
    result = server.sync()
    assert result.action == "full_index", result.error
    assert result.readiness["coverage"] == {"state": "complete"}
    found = {name: server.call("symbol_lookup", symbol=name) for name in EXPECTED}
    assert {
        name: (Path(answer.get("defined_in", "")).name, answer.get("kind"), answer.get("line"))
        for name, answer in found.items()
    } == EXPECTED
    for name in ("class", "WIDGET_API", "Comment", "Stranger", "stat", "Inside", "local", "foo"):
        answer = server.call("symbol_lookup", symbol=name)
        assert answer.get("result") == "not_found", answer

    cpp = {"widget.h", "widget.cc", "a_first.h", "z_last.h"}
    assert _languages(server) == {name: "cpp" if name in cpp else "c" for name in FILES}
    assert found["Widget"]["language"] == "cpp" and found["plain"]["language"] == "c"
    with closing(SQLiteStore(server.info().index_path)) as store:
        for language, word, path in (
            ("cpp", "WIDGET_LIMIT", "widget.h"),
            ("c", "PLAIN_H", "plain.h"),
        ):
            for asked in ("c", "cpp"):
                hits = GenerationBM25(store, server.repo).search(word, language=asked)
                assert [Path(hit["file"]).name for hit in hits] == [path] * (asked == language)


def test_a_header_has_the_same_answer_in_every_build(server):
    """C that becomes C++ and back, a rename, and a full build of the same files."""
    assert server.sync().action == "full_index"
    (server.repo / "plain.h").write_text("class Fresh {};\n", encoding="utf-8")
    (server.repo / "a_first.h").write_text("struct only_c { int a; };\n", encoding="utf-8")
    (server.repo / "widget.h").rename(server.repo / "moved.h")
    _commit(server)
    result = server.sync()
    assert result.action == "incremental_update", result.error
    names = ("plain.h", "a_first.h", "moved.h")
    rows = {name: server.symbols(name) for name in names}
    assert rows["plain.h"] == [("Fresh", "class", 1)]
    assert rows["a_first.h"] == [("only_c", "struct", 1)]
    assert ("ui::detail::Widget", "class", 8) in rows["moved.h"]
    languages = _languages(server)
    assert [languages[name] for name in names] == ["cpp", "c", "cpp"]
    assert server.sync(force_full=True).action == "full_index"
    assert {name: server.symbols(name) for name in names} == rows
    assert _languages(server) == languages


def test_old_index_gets_the_cpp_names_with_the_next_sync(server, monkeypatch):
    (server.repo / "old.c").write_text("int old(void) { return 1; }\n", encoding="utf-8")
    _commit(server)
    assert server.sync().action == "full_index"
    declared = {name: server.symbols(name) for name in FILES}
    with closing(sqlite3.connect(server.info().index_path)) as conn, conn:
        rows = "file_id IN (SELECT id FROM files WHERE language IN ('c', 'cpp'))"
        # Rows as older versions wrote them: every header is C, and no C++ name is there.
        conn.execute("UPDATE files SET language = 'c' WHERE relative_path LIKE '%.h'")
        conn.execute("UPDATE files SET metadata = '{}' WHERE language IN ('c', 'cpp')")
        conn.execute(f"UPDATE symbols SET name = 'namespace', kind = 'variable' WHERE {rows}")
    answer = server.call("symbol_lookup", symbol="Widget")
    assert answer["result"] == "not_found"
    # Not ``old.c``: nothing changed for it.
    assert answer["coverage"]["old_name_file_count"] == len(FILES)
    assert server.manager.recoverable_degraded_languages(server.info()) == {"c", "cpp"}

    parsed = []
    index_file = SandboxedPlugin.indexFile

    def record(self, path, content):
        parsed.append(Path(path).name)
        return index_file(self, path, content)

    monkeypatch.setattr(SandboxedPlugin, "indexFile", record)
    result = server.sync()
    assert result.action == "incremental_update", result.error
    assert sorted(parsed) == sorted(FILES)
    assert result.readiness["coverage"] == {"state": "complete"}
    assert {name: server.symbols(name) for name in FILES} == declared
    assert server.sync().action == "up_to_date"


@pytest.mark.parametrize(
    "text",
    [
        "class A;",
        "MACRO\nclass A {};",
        "namespace a { int f(); }",
        "namespace {\n}",
        "#if X\nusing std::string;\n#endif",
        "template<> struct A<int>;",
        "struct A { A(); ~A(); };",
        "struct A : B { int x; };",
        "struct A { bool get() const; };",
        "void f(const A& a);",
        "std::string f();",
        "enum class A { B };",
        "struct A { private:\n int x; };",
        "struct A { A(A) = delete; };",
        "/* it's */ class A {};",
        "\ufeffclass A {};",
        "\ufeff#pragma once\r\nnamespace größe { int f(); }",
    ],
)
def test_cpp_headers_are_recognized(text):
    assert is_cpp_header(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "struct class a;\nextern struct class b;",
        "int class, template, public;\nint f(int new, int this);",
        '// std::string\n/* class A {}; */\nconst char *s = "class A { a::b";',
        "#define A(x) \\\n  static_cast<int>(x)\n#include <vector>",
        '#ifdef __cplusplus\nextern "C" {\n#endif\nint f(void);',
        "[[gnu::packed]] struct a { unsigned private : 3; };",
        "int f(int a) { return a & a; }\nint c = 1 ? 2 : 3;",
        "@class A;\n@interface B : C {\n@private\n int x;\n}\n@end",
        # Objective-C++ stays as it was.
        "@interface B : C\n- (std::string)name;\n@end\nclass A {};",
    ],
)
def test_c_and_objective_c_headers_stay_c(text):
    assert not is_cpp_header(text)


def _names(text: str) -> list[tuple[str, str]]:
    return [(s["symbol"], s["kind"]) for s in CppPlugin().indexFile("a.cc", text)["symbols"]]


@pytest.mark.parametrize(
    "text, names",
    [
        # Macros that the grammar would take for a name or a type.
        ("class A_API A;\nclass A_API(1) B {};\n", [("B", "class")]),
        (
            "class A_API URL final {};\nstruct MAP final : URL {};\n",
            [("URL", "class"), ("MAP", "struct")],
        ),
        (
            "URL const& get() {}\nA_API const URL* put() {}\n",
            [("get", "function"), ("put", "function")],
        ),
        ("URL volatile* see() {}\n", [("see", "function")]),
        ("struct FOO bar;\nstruct FOO *baz(int a);\n", [("baz", "function")]),
        ("BOOL\nrun(int a);\nDWORD stop(int a);\n", [("run", "function"), ("stop", "function")]),
        ("A_API A::A(int a) : b(a) {}\n", [("A::A", "constructor")]),
        ("void A_CALL A::run() A_LOCKS(b) {}\n", [("A::run", "method")]),
        ("enum E {\n  ONE,\n  LAST\n};\n", [("E", "enum"), ("E::ONE", "enumerator")]),
        (
            "class A_API Öl {};\nA_API Öl* öffnen(int ä) {}\n",
            [("Öl", "class"), ("öffnen", "function")],
        ),
        ("template <class T> void Box<T>::put() {}\n", [("Box::put", "method")]),
        # Function pointers are no functions, and a local type is no symbol.
        ("int (*run)(int);\nint (stop)(int a) { struct S {}; }\n", [("stop", "function")]),
        ("namespace n {}\nint n::f() {}\n", [("n", "namespace"), ("n::f", "function")]),
        ("struct stat a;\nvoid f(struct stat* b);\n", [("f", "function")]),
        ("struct A { A() = default; operator bool() const; };\n", [("A::operator bool", "method")]),
        ("struct { struct Named {}; } a;\n", [("Named", "struct")]),
    ],
)
def test_names_and_kinds(text, names):
    found = _names(text)
    assert set(names) <= set(found)
    assert not {"A_API", "FOO", "a", "S", "stat", "A_CALL"} & {name for name, _kind in found}


def test_a_name_after_a_type_body_has_its_own_line():
    symbols = CppPlugin().indexFile("a.cc", "struct A {\n  enum { X } kind;\n  struct {\n} in;\n};")
    lines = {symbol["symbol"]: symbol["line"] for symbol in symbols["symbols"]}
    assert lines == {"A": 1, "A::kind": 2, "A::in": 4}


def test_deep_and_long_code_ends_no_build():
    """A recursive walk fails on these, and the whole file would have no symbols."""
    values = ", ".join(f"v{number}" for number in range(3000))
    long = CPlugin().indexFile("a.h", f"enum class Long {{ {values} }};\nclass After {{}};\n")
    assert long["language"] == "cpp"
    assert {"Long", "After"} <= {symbol["symbol"] for symbol in long["symbols"]}
    deep = _names("namespace n {" * 2000 + "class Deep {};" + "}" * 2000)
    assert deep[-1][0].endswith("::Deep") and len(deep[-1][0]) < 200
