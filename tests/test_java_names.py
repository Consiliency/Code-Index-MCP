"""Java files are indexed and their declarations found by name (#227)."""

from __future__ import annotations

import importlib
import logging
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

pytest.importorskip("javalang")

from mcp_server.core.parse_failures import files_to_retry  # noqa: E402
from mcp_server.plugins.java_plugin.plugin import _declarations  # noqa: E402
from mcp_server.plugins.plugin_factory import REQUIRED_PLUGIN_EXTRAS  # noqa: E402
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin  # noqa: E402
from mcp_server.storage.sqlite_store import SQLiteStore  # noqa: E402
from mcp_server.watcher.ref_poller import RefPoller  # noqa: E402
from tests.test_declared_symbol_names import PADDING, _commit, _server  # noqa: E402
from tests.test_one_bad_file import no_javalang  # noqa: E402

#: ``javalang`` can parse none of the files with a record, and not the one with a module.
#: The text search took seconds for 50 blanks before a ``;``, and more for each further one.
FILES = {
    "module-info.java": "module a.b {\n    exports a.b;\n}\n",
    "package-info.java": "/** About it. */\n@Deprecated\npackage a.b;\n",
    "Blanks.java": "package a.b;\n\nclass Blanks {\n    void read() throws Exception {\n"
    f"        // the value is here{' ' * 80};\n        call(1);\n    }}\n}}\n",
    **{
        f"Point{n}.java": f"package a.b;\n\nrecord Point{n}(int x, int y) {{\n"
        f"    static int zero{n} = 0;\n\n    Point{n} {{\n        check(x);\n    }}\n}}\n"
        for n in range(6)
    },
    "Shape.java": '''\
package a.b;

import java.util.List;
import static java.lang.Math.*;

/** A word in a comment: int ghost(int a) { */
@Deprecated
public sealed interface Shape<T extends Number> permits Shape.Square {
    int LIMIT = 1, OTHER = 2;

    @Anno("x") // why
    public static <R> R
        pick(Object found) throws IllegalStateException {
        String text = """
            class Textual { void spoken() {} }
            """;
        return switch (found) {
            case Square(int side) when side > LIMIT -> { yield null; }
            case String s when s.isEmpty() -> null;
            default -> new Square(other(1));
        };
    }

    final class Square implements Shape<Integer> {
        private final List<String> names;

        Square(int side) {
            this.names = null;
        }
    }

    enum Color { RED, GREEN; Color next() { return RED; } }

    @interface Anno { String value() default ""; }
}
''',
}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    yield from _server(tmp_path, {**PADDING, **FILES})


def test_a_java_project_is_indexed_and_its_names_are_found(server):
    result = server.sync()
    assert result.action == "full_index", result.error
    assert result.readiness["coverage"] == {"state": "complete"}

    expected = {
        "Blanks": ("class", "Blanks.java", 3),
        "read": ("method", "Blanks.java", 4),
        "Point3": ("record", "Point3.java", 3),
        "zero3": ("field", "Point3.java", 4),
        "Point3.Point3": ("constructor", "Point3.java", 6),
        "Shape": ("interface", "Shape.java", 8),
        "OTHER": ("field", "Shape.java", 9),
        "pick": ("method", "Shape.java", 13),
        "Square": ("class", "Shape.java", 24),
        "names": ("field", "Shape.java", 25),
        "a.b.Shape.Square.Square": ("constructor", "Shape.java", 27),
        "Color": ("enum", "Shape.java", 32),
        "next": ("method", "Shape.java", 32),
        "Anno": ("annotation", "Shape.java", 34),
        "value": ("method", "Shape.java", 34),
        # With the package, as before, and with the outer type.
        "a.b.Shape": ("interface", "Shape.java", 8),
        "Color.next": ("method", "Shape.java", 32),
        "a.b.Shape.Square": ("class", "Shape.java", 24),
        "Shape.Square": ("class", "Shape.java", 24),
        "Shape.pick": ("method", "Shape.java", 13),
    }
    found = {name: server.call("symbol_lookup", symbol=name) for name in expected}
    assert {
        name: (answer.get("kind"), Path(answer.get("defined_in", "")).name, answer.get("line"))
        for name, answer in found.items()
    } == expected
    assert found["pick"]["signature"] == (
        "public static <R> R pick(Object found) throws IllegalStateException"
    )
    # Words of comments, texts and calls, and a type with a part of another name.
    for name in ("ghost", "Textual", "spoken", "other", "check", "call", "hape", "hape.Square"):
        assert server.call("symbol_lookup", symbol=name)["result"] == "not_found", name


def test_a_type_comes_before_all_constructors(server):
    """The file of the constructor is first, and the constructor ends before its type."""
    source = "package a.a;\n\nclass Shape { Shape() {}\n}\n"
    (server.repo / "Before.java").write_text(source, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=server.repo, check=True)
    subprocess.run(["git", "commit", "-qm", "more"], cwd=server.repo, check=True)
    assert server.sync().action == "full_index"
    answer = server.call("symbol_lookup", symbol="Shape")
    assert (answer["kind"], answer["symbol"]) == ("class", "a.a.Shape")
    assert server.call("symbol_lookup", symbol="a.b.Shape")["kind"] == "interface"


def _make_old(index_path: Path) -> None:
    """Give the Java files such rows as versions before #227 wrote."""
    java = "file_id IN (SELECT id FROM files WHERE language = 'java')"
    with closing(sqlite3.connect(index_path)) as conn, conn:
        conn.execute("UPDATE files SET metadata = '{}' WHERE language = 'java'")
        conn.execute(
            f"DELETE FROM symbols WHERE {java} AND kind NOT IN ('class', 'interface', 'method')"
        )
        conn.execute(
            f"UPDATE symbols SET name = 'a.b.' || name, metadata = '{{}}' WHERE {java} "
            "AND kind != 'method'"
        )


def test_old_index_gets_the_java_names_with_the_next_sync(server, monkeypatch):
    assert server.sync().action == "full_index"
    names = [name for name in FILES if name.endswith(".java")]
    declared = {name: server.symbols(name) for name in names}
    _make_old(server.info().index_path)
    answer = server.call("symbol_lookup", symbol="Shape")
    assert answer["result"] == "not_found"
    # Also those without any symbol: the older version stored no enum and no record.
    assert answer["coverage"]["old_name_file_count"] == len(names)
    assert f"{len(names)} Rust, Swift, Kotlin, C#, Java, Dart or C/C++ file(s)" in answer["note"]
    assert server.manager.recoverable_degraded_languages(server.info()) == {"java"}

    # Without the extra no build stores Java files, so a repair would only remove them.
    with monkeypatch.context() as patch:
        no_javalang(patch)
        with closing(SQLiteStore(server.info().index_path)) as store:
            assert files_to_retry(store.get_coverage_marker()) == {}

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
        ("class\nvoid foo() {}\nclass B {}\n", [("B", 3)]),
        ("class\n\nString foo() { return 1; }\n", []),
        ("class A {\n  enum\n  Bar y() {}\n}\n", [("A", 1)]),
        # An error inside the type says nothing about its name.
        ("class\nA { void f() { x = ; } }\n", [("A", 2), ("f", 2)]),
        ("class A {\n  void f( {\n  }\n  void g() {}\n}\n", [("A", 1), ("f", 2), ("g", 4)]),
        ("class A {\n  void g() { new Q(); x = ; }\n  int h;\n}\n", [("A", 1), ("g", 2), ("h", 3)]),
        ("class $Gson$Types { int größe() {} }\n", [("$Gson$Types", 1), ("größe", 1)]),
        ('class A {\n  String s = "\0";\n  void f() {}\n}\n', [("A", 1), ("s", 2), ("f", 3)]),
        ("class A { Object o = new Object() { int b; }; }\n", [("A", 1), ("o", 1), ("b", 1)]),
    ],
)
def test_unfinished_and_odd_java_gives_no_wrong_name(source, names):
    _package, _imports, symbols = _declarations(source)
    assert [(symbol["symbol"], symbol["line"]) for symbol in symbols] == names


def test_a_qualified_name_belongs_to_one_declaration():
    source = """\
package a;
class Foo {
    Object early = new Object() { void run() {} int count; class Inner { void deep() {} } };
    Foo() { class Inner { void deep() {} } }
    static { new Foo() { void run() {} }; }
    void run() { class Inner { int count; } }
    int count;
    class Inner { void deep() {} }
    enum Mode { ON { void run() {} }; void run() {} }
}
"""
    _package, _imports, symbols = _declarations(source)
    names = [symbol["qualified_name"] for symbol in symbols if symbol["qualified_name"]]
    assert names == [
        "a.Foo",
        "a.Foo.early",
        "a.Foo.Foo",
        "a.Foo.run",
        "a.Foo.count",
        "a.Foo.Inner",
        "a.Foo.Inner.deep",
        "a.Foo.Mode",
        "a.Foo.Mode.run",
    ]
    # The others are found by their simple name.
    simple = [symbol["symbol"] for symbol in symbols]
    assert {name: simple.count(name) for name in ("run", "count", "Inner", "deep")} == {
        "run": 5,
        "count": 3,
        "Inner": 4,
        "deep": 3,
    }


def test_java_imports_come_from_the_syntax_tree():
    package, imports, _symbols = _declarations(FILES["Shape.java"])
    assert package == "a.b"
    assert [
        (found.module_path, found.is_static, found.is_wildcard, found.line_number)
        for found in imports
    ] == [("java.util.List", False, False, 3), ("java.lang.Math", True, True, 4)]


def test_the_java_text_search_of_the_analyzers_ends():
    """They search the text if ``javalang`` cannot parse a file. 5000 blanks took hours."""
    code = """if True:
        from mcp_server.plugins.java_plugin.import_resolver import JavaImportResolver
        from mcp_server.plugins.java_plugin.type_analyzer import JavaTypeAnalyzer

        source = "record P() {}" + " " * 5000 + ";\\npublic static final class A<T> extends B {}"
        analyzer = JavaTypeAnalyzer(None)
        analyzer.analyze_file("A.java", source)
        found = analyzer.type_registry["A"]
        assert (found.access_modifier, found.is_static, found.is_final) == ("public", True, True)
        assert found.super_types == ["B"]
        assert JavaImportResolver._extract_class_names(None, source) == ["P", "A"]
    """
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


def _java_rows(server) -> dict[str, list]:
    """The symbols of each Java file that is in the index."""
    with closing(sqlite3.connect(server.info().index_path)) as conn:
        names = conn.execute("SELECT relative_path FROM files WHERE language = 'java'").fetchall()
    return {name: server.symbols(name) for (name,) in names}


def test_java_leaves_an_index_only_with_a_notice_and_comes_back(server, monkeypatch, caplog):
    """Without the extra, an unchanged index, a later commit and its return (#233)."""
    assert server.sync().action == "full_index"
    before = _java_rows(server)
    assert set(before) == set(FILES)

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        no_javalang(patch)
        (server.repo / "more.py").write_text("def more(): pass\n", encoding="utf-8")
        (server.repo / "Blanks.java").write_text("class Blanks { int fresh; }\n", encoding="utf-8")
        _commit(server.repo)
        result = server.sync()
        # The next commit is no full rebuild, and no old answer is left for a changed file.
        assert result.action == "incremental_update", result.error
        assert _java_rows(server) == {}
        coverage = result.readiness["coverage"]
        assert coverage["missing_extras"] == ["javalang"] and coverage["missing_grammars"] == []
        assert coverage["deferred_files"] == len(FILES)
        assert "--extra java" in coverage["remediation"]
        assert f"{len(FILES)} in java (Blanks.java, " in caplog.text
        answer = server.call("symbol_lookup", symbol="pick")
        assert answer["result"] == "not_found" and "javalang" in answer["note"]
        assert server.sync().action == "up_to_date"

    # The extra alone brings them back, without a commit or a full rebuild.
    result = server.sync()
    assert result.action == "incremental_update", result.error
    assert result.readiness["coverage"] == {"state": "complete"}
    after = _java_rows(server)
    assert [name for name, _kind, _line in after.pop("Blanks.java")] == ["Blanks", "fresh"]
    del before["Blanks.java"]
    assert after == before


def test_an_update_of_another_file_keeps_java_without_the_extra(server, monkeypatch):
    assert server.sync().action == "full_index"
    before = _java_rows(server)
    no_javalang(monkeypatch)
    answer = server.call("reindex", path=str(server.repo / "pad1.py"))
    assert "error" not in answer and answer["durable_files"] == 1, answer
    assert _java_rows(server) == before

    # Also in an index that an older version emptied of Java without a notice.
    (server.repo / "more.py").write_text("def more(): pass\n", encoding="utf-8")
    _commit(server.repo)
    assert server.sync().readiness["coverage"]["state"] == "degraded"
    with closing(sqlite3.connect(server.info().index_path)) as conn, conn:
        conn.execute("DELETE FROM index_config WHERE config_key = 'grammar_degradation'")
    answer = server.call("reindex", path=str(server.repo / "pad1.py"))
    assert "error" not in answer and _java_rows(server) == {}, answer


def test_a_running_server_notices_that_the_extra_goes_and_comes_back(server, monkeypatch, tmp_path):
    """The process has loaded the package. A repair that fails is tried again later."""
    package = tmp_path / "path" / "loadedextra" / "__init__.py"
    package.parent.mkdir(parents=True)
    package.write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(package.parents[1])
    # Beside the real one, which the sandbox workers need again afterwards.
    monkeypatch.setitem(REQUIRED_PLUGIN_EXTRAS, "java", ("javalang", "loadedextra"))
    importlib.import_module("loadedextra")
    manager = server.manager
    poller = RefPoller(manager.registry, manager, manager.dispatcher, manager.repo_resolver)
    syncs = []
    sync = manager.sync_repository_index
    monkeypatch.setattr(
        manager, "sync_repository_index", lambda *a, **k: syncs.append(sync(*a, **k)) or syncs[-1]
    )

    def poll() -> list[str]:
        syncs.clear()
        poller._poll_one(server.info())
        return [result.action for result in syncs]

    assert server.sync().action == "full_index"
    before = _java_rows(server)
    package.unlink()
    (server.repo / "more.py").write_text("def more(): pass\n", encoding="utf-8")
    _commit(server.repo)
    assert poll() == ["incremental_update"]
    coverage = server.call("symbol_lookup", symbol="pick")["coverage"]
    assert coverage["missing_extras"] == ["loadedextra"] and coverage["recoverable"] is False
    assert poll() == []

    package.write_text("", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(SandboxedPlugin, "indexFile", lambda *_args: 1 / 0)
        assert poll() == ["failed"]
        assert server.info().staleness_reason == "partial_index_failure"
        assert poll() == []  # Not with every poll ...
    build, failures, due = poller._failed_builds.pop(server.info().repository_id)
    assert failures == 1 and due > time.monotonic()
    poller._failed_builds[server.info().repository_id] = (build, failures, time.monotonic())
    assert poll() == ["full_index"]  # ... but after the wait.
    assert _java_rows(server) == before
    assert poll() == []
