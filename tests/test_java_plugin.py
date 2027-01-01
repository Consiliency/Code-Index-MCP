"""Import resolution, impact analysis and start-up of the Java plugin."""

from __future__ import annotations

from unittest.mock import patch

import pytest

pytest.importorskip("javalang")

from mcp_server.plugins.java_plugin.import_resolver import (  # noqa: E402
    JavaImportInfo,
    JavaImportResolver,
)
from mcp_server.plugins.java_plugin.plugin import Plugin  # noqa: E402

SOURCES = {
    "A.java": "package p; public class A { void a() { new B().b(); } }",
    "B.java": "package p; public class B { void b() { new A().a(); } }",
    "C.java": "package p; public class C { void c() { new B().b(); } }",
    "Nest.java": "package p; public class Nest { class Inner { class Core {} } class Shared {} }",
    "Other.java": "package p; public class Other { class Shared {} }",
    "Shared.java": "package p; public class Shared {} class Beside {}",
    "Twin.java": "package p; public class Twin { class Shared {} }",
    "DTest.java": "package p; public class DTest { void d() { new C().c(); } }",
}


@pytest.fixture
def project(monkeypatch, tmp_path):
    root = tmp_path / "project"
    package = root / "src/main/java/p"
    package.mkdir(parents=True)
    for name, source in SOURCES.items():
        (package / name).write_text(source, encoding="utf-8")
    (root / "pom.xml").write_text("<project/>", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setenv("MCP_SKIP_PLUGIN_PREINDEX", "true")
    return package


def test_java_imports_resolve(project):
    resolver = JavaImportResolver(project.parents[3])

    def resolve(statement):
        return resolver.resolve_import(resolver.parse_import_statement(statement), project)

    for name in SOURCES:
        assert resolve(f"import p.{name.removesuffix('.java')};") == project / name
    # The file with the name of the class wins over nested classes of that name.
    assert resolve("import p.Beside;") == project / "Shared.java"
    assert resolve("import p.Nest.Inner;") == project / "Nest.java"
    assert resolve("import p.Nest.Inner.Core;") == project / "Nest.java"
    assert resolve("import p.Missing.Inner;") is None
    assert resolve("import p.*;") == project
    assert resolve("import java.util.List;") is None
    assert resolve("import java.util.*;") is None
    assert resolve("import static java.lang.Math.max;") is None

    resolver.add_import("X.java", JavaImportInfo(module_path="p.A"))
    assert resolver.get_import_graph() == {"X.java": {str(project / "A.java")}}


@pytest.mark.parametrize("order", [("main", "test"), ("test", "main")])
def test_an_import_prefers_the_main_file_over_the_test_file(project, order):
    root = project.parents[3]
    for part in order:
        folder = root / f"src/{part}/java/a"
        folder.mkdir(parents=True)
        (folder / "Util.java").write_text("package a; public class Util {}")
    # A test file named after a class still wins over a nested class of that name.
    (root / "src/test/java/a/Deep.java").write_text("package a; public class Deep {}")
    (root / "src/main/java/a/Outer.java").write_text("package a; class Outer { class Deep {} }")
    resolver = JavaImportResolver(root)

    def resolve(statement):
        return resolver.resolve_import(resolver.parse_import_statement(statement), project)

    assert resolve("import a.Util;") == root / "src/main/java/a/Util.java"
    assert resolve("import a.Deep;") == root / "src/test/java/a/Deep.java"


def test_impact_analysis_ends_for_files_that_use_each_other(project):
    plugin = Plugin()
    # Relative, because pytest's own directory names contain "test".
    names = {name: f"src/main/java/p/{name}" for name in SOURCES}
    for name, path in names.items():
        plugin.indexFile(path, SOURCES[name])

    def impact(name):
        found = plugin.cross_file_analyzer.analyze_impact(names[name])
        return {key: sorted(path.rpartition("/")[2] for path in found[key]) for key in found}

    assert impact("A.java") == {
        "direct_dependents": ["B.java"],
        "transitive_dependents": ["C.java"],
        "affected_tests": [],
    }
    assert impact("B.java") == {
        "direct_dependents": ["A.java", "C.java"],
        "transitive_dependents": ["DTest.java"],
        "affected_tests": [],
    }
    assert impact("C.java") == {
        "direct_dependents": ["DTest.java"],
        "transitive_dependents": [],
        "affected_tests": ["DTest.java"],
    }


@pytest.mark.parametrize("skip, runs", [("true", 0), ("false", 1)])
def test_java_plugin_preindexes_only_when_asked(monkeypatch, project, skip, runs):
    monkeypatch.setenv("MCP_SKIP_PLUGIN_PREINDEX", skip)
    with patch.object(Plugin, "indexFile", autospec=True) as index_file:
        plugin = Plugin()
    assert index_file.call_count == runs * len(SOURCES)
    # The build files are known either way.
    assert plugin._project_root == project.parents[3]
    assert [path.name for path in plugin._build_files] == ["pom.xml"]


def test_java_plugin_knows_the_files_it_preindexed(monkeypatch, project):
    monkeypatch.setenv("MCP_SKIP_PLUGIN_PREINDEX", "false")
    assert sorted(Plugin()._file_symbols) == sorted(str(project / name) for name in SOURCES)


@pytest.mark.parametrize("error", [MemoryError(), OSError(5, "Input/output error")])
def test_failure_of_the_machine_is_not_taken_for_a_bad_file(project, monkeypatch, error):
    plugin = Plugin()

    def fail(_content):
        raise error

    monkeypatch.setattr("mcp_server.plugins.java_plugin.plugin.acquire_parser", fail)
    with pytest.raises(type(error)):
        plugin.indexFile("A.java", "class A {}")
