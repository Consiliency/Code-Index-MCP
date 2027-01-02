"""C++ names in ``.h`` files, unnamed namespaces and ``extern "C"`` are found (#231)."""

from __future__ import annotations

import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest

from mcp_server.plugins.c_plugin import plugin as c_plugin
from mcp_server.plugins.c_plugin.plugin import Plugin as CPlugin
from mcp_server.plugins.cpp_plugin.declarations import is_cpp_header, macro_spans
from mcp_server.plugins.cpp_plugin.plugin import Plugin as CppPlugin
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
from mcp_server.storage import sqlite_store
from mcp_server.storage.search_readers import GenerationBM25
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils import grammar_cache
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
struct c_handle;
struct deep {
  int a;
};
#ifdef __cplusplus
}
class Guarded {};
#endif
#endif
"""

FILES = {
    "widget.h": WIDGET,
    "widget.cc": SOURCE,
    "plain.h": PLAIN_C,
    "a_first.h": "struct Hidden;\nclass Buried;\nclass Later;\nnamespace z { class Later; }\n"
    "struct Again { using Later = z::Later; typedef struct Hidden Hidden; };\n",
    # Files without symbols, which older versions could have missed.
    "bare.cc": "using namespace std;\n",
    "bare.h": "int prototype(void);\n",
    # A mention, which is a symbol in C.
    "a_use.h": "struct deep *use(void);\n",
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
    "deep": ("plain.h", "struct", 14),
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
    for name in (
        "class",
        "WIDGET_API",
        "Comment",
        "Stranger",
        "stat",
        "Inside",
        "local",
        "Guarded",
    ):
        answer = server.call("symbol_lookup", symbol=name)
        assert answer.get("result") == "not_found", answer

    cpp = {"bare.cc", "widget.h", "widget.cc", "a_first.h", "z_last.h"}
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


#: Small headers, one sign each. Without a table a lost or a too wide sign is not noticed.
CPP_HEADERS = [
    "class A;",
    "MACRO\nclass A {};",
    "\ufeffclass A {};",
    "/* it's */ class A {};",
    "namespace a { int f(); }",
    "namespace a\n{\nint f();\n}",
    "namespace {\n}",
    "inline namespace v1 {}",
    "namespace A_API a {}",
    "\ufeff#pragma once\r\nnamespace größe { int f(); }",
    "#if X\nusing std::string;\n#endif",
    "using A = int;",
    "template<> struct A;",
    "template <typename T> T f(T a);",
    "template<int N> int f();",
    "struct A { friend void f(); };",
    "struct A : B { int x; };",
    "struct A\n  : B\n{\n};",
    "struct A { bool get() const; };",
    "struct A { bool get() const { return b; } };",
    "struct A { void f() noexcept; };",
    "struct A { private:\n int x; };",
    "struct A { public slots:\n void x(); };",
    "struct A { virtual void f(); };",
    "struct A { explicit A(int a); };",
    "struct A { explicit operator bool(); };",
    "struct A { A(); ~A(); };",
    "struct A { A(A) = delete; };",
    "struct A { A() = default; };",
    "struct A { bool operator==(A b); };",
    "struct A { A& operator=(A b); };",
    "struct A { int operator()(int a); };",
    "constexpr int f(int a) { return a; }",
    "inline constexpr int a = 1;",
    "void f(const A& a);",
    "std::string f();",
    "inline int f(float a) { return static_cast<int>(a); }",
    "enum class A { B };",
    "enum class A\n{ B };",
    "enum struct A : char;",
    # A directive with ``/*`` in a text or a comment hides nothing.
    '#define A "*/*"\nclass B {};\n/* */',
    "#define A 1 // see /* there\nclass B {};\n/* */",
    # Nothing here is for C.
    "#ifndef A_H\n#define A_H\n#if __cplusplus >= 201103L\nclass A {};\n#endif\n#endif",
]
C_HEADERS = [
    "",
    "struct class a;\nextern struct class b;",
    "int class, template, public;\nint f(int new, int this);",
    '// std::string\n/* class A {}; */\nconst char *s = "class A { a::b";',
    "#define A(x) \\\n  static_cast<int>(x)\n#include <vector>",
    "[[gnu::packed]] struct a { unsigned private : 3; };",
    "int f(int a) { return a & a; }\nint c = 1 ? 2 : 3;",
    "struct a { int explicit_diff_merges; };\nvoid explicit_bzero(void *a, int n);",
    "struct a {\n  int b;\n};\nexplicit_t b;\nusing_t c;\nclass_t d;\nvirtual_t e;",
    "static inline u32 f(u32 x) { return (u32)~swab(x); }",
    "static inline u32 f(u32 x) { return x &\n  ~swab(x) & ~swab(); }",
    "static inline void f(struct e *e, T v) { e->operator = (T)v; e->operator = (T *)v; }",
    "static inline int f(int operator) { if (operator == (3)) return 1; return operator * (2); }",
    "enum e : int { A };\ntypedef enum State : NSUInteger State;",
    "constexpr int a = 1;\nstatic constexpr int b[] = {1, 2};",
    "static inline int f(int template) { return 1 &&\n  template < 3; }",
    "static inline void f(int *p, int delete) { if (p) *p = delete; }",
    '#define A "*/*"\nint a;',
    # C++ for C++ compilers only.
    '#ifdef __cplusplus\nextern "C" {\n#endif\nint f(void);',
    "#ifdef __cplusplus\nclass A {};\n#endif\nint f(void);",
    "#if defined(__cplusplus)\nclass A {};\n#endif\nint f(void);",
    "#if defined __cplusplus && X\nclass A {};\n#endif\nint f(void);",
    "#  if __cplusplus >= 201103L /* 11 */\nclass A {};\n#  endif\nint f(void);",
    "#ifdef __cplusplus\n#if X\nclass A {};\n#else\nclass B {};\n#endif\nclass C {};\n#endif\nint a;",
    "#ifdef __cplusplus\nclass A {};\n#else\nstruct a { int b; };\n#endif",
    "#ifndef __cplusplus\nstruct a { int b; };\n#else\nclass A {};\n#endif",
    "#if !defined(__cplusplus)\nstruct a { int b; };\n#elif X\nclass A {};\n#else\nclass B {};\n#endif",
    "#if X\nint a;\n#elif defined(__cplusplus)\nclass A {};\n#else\nint b;\n#endif",
    "#if X\n#endif\n#endif\n#else\nint a;",
    "#ifdef __cplusplus\nnamespace a {\n#endif\n#define A 1\n#ifdef __cplusplus\n}\n#endif",
    "@class A;\n@interface B : C {\n@private\n int x;\n}\n@end",
    # Objective-C++ stays as it was.
    "@interface B : C\n- (std::string)name;\n@end\nclass A {};",
]


def test_c_files_do_not_wait_for_the_cpp_grammar(server, monkeypatch):
    """A C++ header is read as C until the grammar is there, and then once more."""
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")  # To take the grammar away here.
    for name in ("widget.cc", "bare.cc"):
        (server.repo / name).unlink()
    _commit(server)
    missing = lambda language: "cpp" if language == "cpp" else None  # noqa: E731
    with monkeypatch.context() as patch:
        patch.setattr(c_plugin, "unavailable_grammar", missing)
        patch.setattr(sqlite_store, "unavailable_grammar", missing)
        patch.setattr(
            grammar_cache,
            "_missing_to_parse",
            lambda language, _available: [language] if language == "cpp" else [],
        )
        assert server.sync().action == "full_index"
        assert set(_languages(server).values()) == {"c"}
        assert ("plain", "struct", 8) in server.symbols("plain.h")
        assert ("WIDGET_LIMIT", "macro", 2) in server.symbols("widget.h")
        coverage = server.call("symbol_lookup", symbol="Widget")["coverage"]
        assert coverage["state"] == "degraded" and coverage["recoverable"] is False
        assert coverage["unavailable_languages"] == coverage["missing_grammars"] == ["cpp"]
        assert coverage["deferred_files"] == 3
        # Nothing to repair yet, so no sync is repeated without end.
        assert server.manager.recoverable_degraded_languages(server.info()) == set()
        assert server.sync().action == "up_to_date"
    # The grammar is there, and the next sync reads the headers as C++.
    assert server.call("symbol_lookup", symbol="Widget")["coverage"]["recoverable"] is True
    assert server.sync().action == "incremental_update"
    answer = server.call("symbol_lookup", symbol="Widget")
    assert answer["kind"] == "class" and "coverage" not in answer
    assert server.sync().action == "up_to_date"


@pytest.mark.parametrize("text", CPP_HEADERS)
def test_cpp_headers_are_recognized(text):
    assert is_cpp_header(text)


@pytest.mark.parametrize("text", C_HEADERS)
def test_c_and_objective_c_headers_stay_c(text):
    assert not is_cpp_header(text)


#: ``{}`` is a long run of blanks, or something that is blank for the patterns.
LONG = [
    "EMBED name {};\n",
    "EMBED {} name;\n",
    "EMBED{}(a) b;\n",
    "class {} FOO {} ;\n",
    "class FOO Bar {} ;\n",
    "void {} FOO {} ;\n",
    "f() {} FOO {} ;\n",
    "f() {} noexcept {} = {} 1;\n",
    "FOO\n{}\na {} ;\n",
    "FOO a<b {} ;\n",
    "f() {} const {} noexcept{}(a) {} FOO{}(a) {} -> {} ;\n",
    "f() {} override {} final {} && {} FOO {} = {} 0;\n",
    "f() FOO {} : {} a {} (b);\n",
    "FOO(a, {} 0) {} ;\n",
    "static {} FOO {} a {} b;\n",
    "FOO(a{}) {} \n {} a;\n",
    "class {} a {} FOO {} ;\n",
    "a {} b:: {} *c();\n",
    "#if {}\n{} : a {}\n#endif {} a\n",
    "__has_include( {} <a {} b>)\n",
    "enum a {} {{ {} ;\n",
]
#: Repeated, as one line or as many.
REPEATED = [
    "FOO ",
    "FOO\n",
    "FOO a<",
    "FOO a::",
    "FOO const ",
    "class FOO ",
    "struct FOO(",
    ") FOO ",
    ") const ",
    ") const FOO",
    ") noexcept(",
    ") noexcept(a) FOO(b) ",
    ") override FOO ",
    ") final FOO(a(b)) ",
    ") & FOO && ",
    ") throw() FOO\n",
    ") FOO -> ",
    ") FOO : a<",
    ") = default",
    "FOO(",
    "FOO(a,",
    "FOO(a,\n",
    "FOO(a)\n",
    "FOO(a)\nb(\n",
    "static FOO ",
    "static [[a]] ",
    "class a FOO ",
    "enum class ",
    "a b::",
    "#if a\n:\n",
    "#if a\n: b\n#endif\n",
    "__has_include(<",
    "enum {\n#define a\n",
    "enum a",
    "GUARDED_BY(",
    "namespace ",
    "namespace a\n{\n",
    "constexpr a\n",
    "operator = (a<",
    "#if A\n",
    "#ifdef __cplusplus\n",
    "#else\n",
    '#"\\"',
    'R"a(',
    "~a ",
]


def _seconds(text: str) -> float:
    """The best of three, so that a busy machine does not count."""
    best = float("inf")
    for _ in range(3):
        start = time.perf_counter()
        is_cpp_header(text)
        macro_spans(text)
        best = min(best, time.perf_counter() - start)
    return best


def test_cost_grows_with_the_file():
    """40,000 characters take milliseconds. With a cost by their square, it is seconds."""
    size = 40_000
    texts = {unit: unit * (size // len(unit)) for unit in REPEATED}
    for form in LONG:
        for run in (" " * size, "\n" * size, f"/*{'x' * size}*/", f'"{'x' * size}"'):
            texts[f"{form} {run[:3]}"] = form.replace("{{", "{").replace("{}", run)
    assert {name: taken for name, text in texts.items() if (taken := _seconds(text)) > 0.25} == {}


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
        ("A_API std::map<K, std::vector<int>> f();\n", [("f", "function")]),
        ("enum A_API Color { RED };\n", [("Color", "enum"), ("Color::RED", "enumerator")]),
        ("struct B { int y A_GUARDED_BY(mu()); };\n", [("B::y", "field")]),
        ("BOOL WINAPI main(int a) {}\n", [("main", "function")]),
        ("class Foo A_FINAL : public B {};\n", [("Foo", "class")]),
        ("class A_API [[nodiscard]] Foo A_FINAL {};\n", [("Foo", "class")]),
        (
            "enum class A1 { ONE };\nenum Kind A_TYPE(: int) { TWO };\n",
            [("A1", "enum"), ("Kind", "enum")],
        ),
        ("static A_INLINE A_PURE B::C\nrun(int a);\n", [("run", "function")]),
        ("[[nodiscard]] A_INLINE std::optional<int>\nrun() {}\n", [("run", "function")]),
        (
            "struct B {\n  A_X A_Y\n  operator bool() const A_Z {}\n};\n",
            [("B::operator bool", "method")],
        ),
        ('A_PUSH\nA_OFF("-W")\n\nnamespace n {\nint f() {}\n}\n', [("n::f", "function")]),
        (
            "struct B {\n  int f();\n  A_X(&&)\n  A_X(<)\n};\n",
            [("B", "struct"), ("B::f", "method")],
        ),
        (
            "A_OFF(4251 \\\n/* a */)\nA_flag(b);\nnamespace n {\nint f() {}\n}\n",
            [("n::f", "function")],
        ),
        (
            "A_VALUE(void, );\nA_VALUE(char, '\\0');\nA_VALUE(int, 0);\nclass B {};\n",
            [("B", "class")],
        ),
        (
            "struct B {\n  static T C::*get(D*) { return 0; }\n  int f();\n};\n",
            [("B::get", "method"), ("B::f", "method")],
        ),
        # Directives in places where the grammar has none.
        (
            "class B\n#ifndef A_X\n    : public C\n#endif\n{\n  int f();\n};\n",
            [("B", "class"), ("B::f", "method")],
        ),
        (
            'enum B : int {\n#define A_X(a) a,\n#include "x.def"\n  ONE\n};\n',
            [("B", "enum"), ("B::ONE", "enumerator")],
        ),
        (
            "#if A_Y && __has_include(<a/b.h>)\nclass B {};\n#endif\nclass C {};\n",
            [("B", "class"), ("C", "class")],
        ),
        # A local type is no symbol.
        ("int (stop)(int a) { struct S {}; }\n", [("stop", "function")]),
        ("namespace n {}\nint n::f() {}\n", [("n", "namespace"), ("n::f", "function")]),
        ("struct stat a;\nvoid f(struct stat* b);\n", [("f", "function")]),
        ("struct A { A() = default; operator bool() const; };\n", [("A::operator bool", "method")]),
        ("struct { struct Named {}; } a;\n", [("Named", "struct")]),
    ],
)
def test_names_and_kinds(text, names):
    found = _names(text)
    assert set(names) <= set(found)
    assert not {"A_API", "FOO", "a", "S", "stat", "A_CALL", "B::A_GUARDED_BY"} & {
        name for name, _kind in found
    }


#: What can be between the parameters and the body, with macros anywhere in it.
AFTER_PARAMETERS = [
    "A_X",
    "A_X A_Y(mu) A_Z",
    "A_X(mu(), a(b))",
    "const A_X",
    "const A_X(mu)",
    "const volatile A_X",
    "noexcept A_X",
    "noexcept(noexcept(g(a(1)))) A_X(mu)",
    "const noexcept A_X noexcept A_Y",
    "throw() A_X",
    "& A_X",
    "const&& A_X(mu)",
    "override A_X",
    "final A_X(mu)",
    "A_X override",
]


@pytest.mark.parametrize("words", AFTER_PARAMETERS)
def test_macros_after_the_parameters(words):
    """Not one of them hides the method or becomes a name, and the next method is there too."""
    for end in (" {}", "\n  {}", ";", " = 0;", " = delete;", " -> int {}", " -> int;"):
        text = f"struct B {{\n  auto f(int a) {words}{end}\n  int next();\n}};\n"
        expected = [("B", "struct"), ("B::f", "method"), ("B::next", "method")]
        assert _names(text) == expected, text
    for text in (f"B& operator=(const B&) {words} = default;", f"B(int a) {words} : c(a) {{}}"):
        assert len(_names(f"struct B {{\n  {text}\n  int next();\n}};\n")) == 3, text
    assert _names(f"int f() {{ return (a) {words}; }}\nint g() {{}}\n")[-1] == ("g", "function")


@pytest.mark.parametrize(
    "head",
    [
        "class B\n#ifdef A_X\n    : public C\n#else\n    : public D\n#endif\n{",
        "class a_api B : public C {",
        "a_macro namespace n {",
    ],
)
def test_definitions_in_a_body_that_is_none(head):
    """The grammar takes a class or a namespace it cannot read for a function."""
    inside = "template <class T>\nvoid one(T a) {}\nexplicit B(int a) {}\nEACH(a, b) {}\n"
    found = dict(_names(f"{head}\n{inside}struct C {{}};\nint two() const {{}}\n}};\n"))
    assert found == {"one": "function", "B": "function", "C": "struct", "two": "function"}
    # These are in a function.
    assert _names("int f() { struct C { int g() {} }; EACH(a, b) {} }\n") == [("f", "function")]


def test_function_pointers_are_no_functions():
    assert _names("int (*run)(int);\nvoid (*const go[2])(int);\nint (stop)(int a) {}\n") == [
        ("stop", "function")
    ]
    text = "class A { int (*run)(int); int go(int); };"
    assert _names(text) == [("A", "class"), ("A::run", "field"), ("A::go", "method")]


SIGNATURES = """\
unsigned long long total(unsigned long long big, char** argv) { return 0; }
class Foo {
  virtual const char* title(const Foo& a, int (*cb)(int)) const noexcept override;
  static inline int* make(int b = 3) { return 0; }
  explicit Foo(int size) : size_(size) {}
  explicit operator bool() const;
  static int *first, second, third[4];
};
template <typename T,
          int N>  // a comment
static T& at(T (&list)[N], /* no */ int i) { return list[i]; }
auto arrow(int a) -> std::vector<int> { return {}; }
const int& ref(void) { return n; }
typedef int (*Callback)(int, void*);
typedef struct Node {
  int a;
} Node, *NodeP;
using Handler = std::function<void(const Foo&)>;
template <class T>
concept Small = sizeof(T) < 9;
"""


def test_signatures_are_those_of_the_source():
    found = {}
    for symbol in CppPlugin().indexFile("a.hpp", SIGNATURES)["symbols"]:
        found.setdefault(symbol["symbol"], (symbol["line"], symbol["signature"]))
    node = "typedef struct Node { int a; } Node, *NodeP"
    assert found == {
        "total": (1, "unsigned long long total(unsigned long long big, char** argv)"),
        "Foo": (2, "class Foo"),
        "Foo::title": (
            3,
            "virtual const char* title(const Foo& a, int (*cb)(int)) const noexcept override",
        ),
        "Foo::make": (4, "static inline int* make(int b = 3)"),
        "Foo::Foo": (5, "explicit Foo(int size)"),
        "Foo::operator bool": (6, "explicit operator bool() const"),
        "Foo::first": (7, "static int *first"),
        "Foo::second": (7, "static int second"),
        "Foo::third": (7, "static int third[4]"),
        "at": (11, "template<typename T, int N> static T& at(T (&list)[N], int i)"),
        "arrow": (12, "auto arrow(int a) -> std::vector<int>"),
        "ref": (13, "const int& ref(void)"),
        "Callback": (14, "typedef int (*Callback)(int, void*)"),
        "Node": (15, node),
        "NodeP": (15, node),
        "Node::a": (16, "int a"),
        "Handler": (18, "using Handler = std::function<void(const Foo&)>"),
        "Small": (20, "template<class T> concept Small = sizeof(T) < 9"),
    }
    long = (f"int f({'int a, ' * 5000}int b);", f"class A : {'public B, ' * 9000}public C {{}};")
    for text in long:
        signature = CppPlugin().indexFile("a.hpp", text)["symbols"][0]["signature"]
        assert 900 < len(signature) < 1100
    text = "template <>\nstruct A<B,  // one\n         /* two */ C> : n::D</* three */ E> {};\n"
    (symbol,) = CppPlugin().indexFile("a.hpp", text)["symbols"]
    assert symbol["symbol"] == "A<B, C>"
    assert symbol["signature"] == "template<> struct A<B, C> : n::D< E>"


def test_deep_and_long_code_ends_no_build():
    """A recursive walk fails on these, and the whole file would have no symbols."""
    values = ", ".join(f"v{number}" for number in range(3000))
    long = CPlugin().indexFile("a.h", f"enum class Long {{ {values} }};\nclass After {{}};\n")
    assert long["language"] == "cpp"
    assert {"Long", "After"} <= {symbol["symbol"] for symbol in long["symbols"]}
    deep = _names("namespace n {" * 2000 + "class Deep {};" + "}" * 2000)
    assert deep[-1][0].endswith("::Deep") and len(deep[-1][0]) < 500
