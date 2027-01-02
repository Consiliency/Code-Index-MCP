"""Symbols have the name their source declares, never a syntax node type (#218)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from chunker import chunk_text

from mcp_server.core.parse_failures import DECLARED_NAMES_LANGUAGES, files_to_retry
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.gateway import _COVERAGE_HEADER, _note_coverage
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    classify_coverage,
    coverage_note,
)
from mcp_server.plugins.csharp_plugin.plugin import Plugin as CSharpPlugin
from mcp_server.plugins.generic_treesitter_plugin import GenericTreeSitterPlugin
from mcp_server.plugins.plugin_factory import (
    SPECIFIC_PLUGIN_MODULES,
    SPECIFIC_PLUGINS,
    PluginFactory,
)
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
from mcp_server.plugins.swift_plugin.plugin import Plugin as SwiftPlugin
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.chunker_adapter import _DECLARED_KINDS, ChunkerAdapter
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo
from tests.test_embedding_provenance import _FakeProvenanceProvider
from tests.test_v13_data_storage import _build_semantic_fixture, runtime  # noqa: F401

RUST = """\
impl Shape {
    pub fn area(&self) -> u8 { 1 }
}

#[derive(Debug)]
pub struct Shape<T> {
    side: T,
}

enum Color { Red }
union Bits { a: u8 }
type Alias = u8;
pub trait Draw {
    const LIMIT: u8;
    fn outline(&self) {}
}
impl Draw for Color {}
mod inner {
    pub struct Nested;
    type Near = u8;
}
static NAME: u8 = 1;
macro_rules! shout { () => {} }
struct enum_item;
const _: () = ();
extern "C" { fn external(); }
struct Größe;
fn öffnen() {}
"""

SWIFT = """\
extension Point {
    func away() {}
}

struct Point<T>: Codable {
    var x: Int = 1
    class var shared: Int { 1 }
    init() {}
    func move() { let local = 1 }
}

enum Color { case red }
protocol Shape {}
final class Box<T>: Base {}
actor Bank {}
let (left, right) = (1, 2)

@propertyWrapper
struct Clamped {
}
func test() {
    final actor Worker {}
    @propertyWrapper
    struct Trimmed { var wrappedValue: Int }
}
var made: Int {
    let size = 1
    @resultBuilder struct Maker {}
    return size
}
struct Größe {}
func öffnen() {}
"""

KOTLIN = """\
package shapes

interface Shape {
    fun area(): Int
}

data class Point(val x: Int)
enum class Color { RED, GREEN }
fun interface Action { fun run() }

object Single {
    fun hit() { val local = 1 }
}

class Box<T> {
    val size = 1
    companion object {
        fun make() {}
    }
}

class Owner {
    companion object Factory {
    }
}
val (left, right) = Pair(1, 2)
val listener = object : Shape { override fun area() = 1 }
class Größe
fun 計算する() {}
"""

CSHARP = """\
using System;

namespace Shop;

public class Invoice
{
    public int Number { get; set; }

    [Obsolete]
    public string Title { get; init; }


    public void Print()
    {
    }
}

public sealed partial class Größe<T> : IComparable, IMaß
{
    private int höhe = 1, länge;
    public int Übersicht { get; }

    public event EventHandler Geändert;

    public async Task Öffnen(int tiefe)
    {
        await Schließen();
        Aufräumen();
        zähler = new Überblick { A = 1 };
    }

    private Task Schließen() { return null; }
    void Aufräumen() {}
    int zähler;
}

public interface IMaß
{
}
struct Überblick {}
enum Fuß { Links }
record 数据 {}
class Gro\u0308ße2 {}
"""

#: Language: file name, source, and the exact kind and line of each name.
DECLARED = {
    "c": (
        "a.c",
        "struct CPoint { int x; };\nenum CColor { RED };\nint c_run(void) { return 1; }\n",
        {"CPoint": ("struct", 1), "CColor": ("enum", 2), "c_run": ("function", 3)},
    ),
    "cpp": (
        "b.cpp",
        "class Engine {};\nstruct Wheel {};\nenum Gear { LOW };\nvoid drive() {}\n",
        {
            "Engine": ("class", 1),
            "Wheel": ("struct", 2),
            "Gear": ("enum", 3),
            "drive": ("function", 4),
        },
    ),
    "csharp": (
        "c.cs",
        CSHARP,
        {
            "Invoice": ("class", 5),
            "Title": ("property", 10),
            "Print": ("method", 13),
            "Größe": ("class", 18),
            "höhe": ("field", 20),
            "Übersicht": ("property", 21),
            "Geändert": ("event", 23),
            "Öffnen": ("method", 25),
            "Schließen": ("method", 32),
            "Aufräumen": ("method", 33),
            "zähler": ("field", 34),
            "IMaß": ("interface", 37),
            "Überblick": ("struct", 40),
            "Fuß": ("enum", 41),
            "数据": ("record", 42),
            "Gro\u0308ße2": ("class", 43),
        },
    ),
    "css": ("d.css", "body { margin: 0 }\n.card { color: red }\n", {".card": ("class", 2)}),
    "dart": (
        "e.dart",
        "class Widget {}\nmixin Glow {}\nenum Mode { on }\nvoid launch() {}\n",
        {
            "Widget": ("class", 1),
            "Glow": ("mixin", 2),
            "Mode": ("enum", 3),
            "launch": ("function", 4),
        },
    ),
    "go": (
        "f.go",
        "package p\n\ntype Server struct{}\n\ntype Runner interface{ Run() }\n\n"
        "const limit = 1\n\nfunc (s *Server) Start() {}\n",
        {"Server": ("type", 3), "Runner": ("type", 5), "Start": ("method", 9)},
    ),
    "html": ("g.html", '<div>\n<p id="intro">a</p>\n</div>\n', {"#intro": ("id", 2)}),
    "java": (
        "h.java",
        "public class Ledger {\n    void post() {}\n}\n",
        {"Ledger": ("class", 1), "post": ("method", 2)},
    ),
    "javascript": (
        "i.js",
        "class Panel {}\nfunction render() {}\n",
        {"Panel": ("class", 1), "render": ("function", 2)},
    ),
    "kotlin": (
        "j.kt",
        KOTLIN,
        {
            "Shape": ("interface", 3),
            "Point": ("class", 7),
            "Color": ("enum", 8),
            "Action": ("interface", 9),
            "Single": ("object", 11),
            "hit": ("function", 12),
            "Box": ("class", 15),
            "make": ("function", 18),
            "Größe": ("class", 28),
            "計算する": ("function", 29),
        },
    ),
    "markdown": ("k.md", "# Overview\n\ntext\n", {"Overview": ("heading", 1)}),
    "python": (
        "l.py",
        "class Parser:\n    def feed(self):\n        pass\n",
        {"Parser": ("class", 1), "feed": ("method", 2)},
    ),
    "rust": (
        "m.rs",
        RUST,
        {
            "area": ("function", 2),
            "Shape": ("struct", 6),
            "Color": ("enum", 10),
            "Bits": ("union", 11),
            "Alias": ("type", 12),
            "Draw": ("trait", 13),
            "outline": ("function", 15),
            "Nested": ("struct", 19),
            "Near": ("type", 20),
            # A real name that looks like a node type.
            "enum_item": ("struct", 24),
            "Größe": ("struct", 27),
            "öffnen": ("function", 28),
        },
    ),
    "swift": (
        "n.swift",
        SWIFT,
        {
            "away": ("function", 2),
            "Point": ("struct", 5),
            "move": ("function", 9),
            "Color": ("enum", 12),
            "Shape": ("protocol", 13),
            "Box": ("class", 14),
            "Bank": ("actor", 15),
            "Clamped": ("struct", 18),
            # Inside code the text search of the Swift plugin finds them.
            "Worker": ("actor", 22),
            "Trimmed": ("propertyWrapper", 23),
            "Maker": ("resultBuilder", 28),
            "Größe": ("struct", 31),
            "öffnen": ("function", 32),
        },
    ),
    "typescript": (
        "o.ts",
        "interface Props {}\ntype Id = string;\nenum Level { Low }\nclass Store {}\n",
        {
            "Props": ("interface", 1),
            "Id": ("type", 2),
            "Level": ("enum", 3),
            "Store": ("class", 4),
        },
    ),
}


def _csharp(source: str) -> list[tuple[str, str, int]]:
    symbols = CSharpPlugin().indexFile("a.cs", source)["symbols"]
    return [(symbol["symbol"], symbol["kind"], symbol["line"]) for symbol in symbols]


def _server(tmp_path: Path, files: dict[str, str]):
    repo, repo_id = build_temp_repo(tmp_path, "repo", seed_files=files)
    with boot_test_server(tmp_path, [repo], seed_indexes=False) as handle:
        manager = handle.repo_resolver._index_manager

        def symbols(path: str) -> list[tuple[str, str, int]]:
            with closing(sqlite3.connect(handle.registry.get(repo_id).index_path)) as conn:
                return conn.execute(
                    "SELECT s.name, s.kind, s.line_start FROM symbols s "
                    "JOIN files f ON f.id = s.file_id WHERE f.relative_path = ? ORDER BY 3, 1",
                    (path,),
                ).fetchall()

        try:
            yield SimpleNamespace(
                repo=repo,
                manager=manager,
                symbols=symbols,
                info=lambda: handle.registry.get(repo_id),
                sync=lambda **options: manager.sync_repository_index(repo_id, **options),
                call=lambda tool, **arguments: handle.call_tool(
                    tool, {"repository": str(repo), **arguments}
                ),
            )
        finally:
            handle.dispatcher.shutdown()
            handle.store_registry.shutdown()


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """One repository per language, all in one real build with the sandbox workers.

    ``symbol_lookup`` gives one definition, so each language has its own repository.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
        patch.setenv("MCP_ENABLE_MULTI_REPO", "false")
        patch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
        repos, tmp_path = {}, tmp_path_factory.mktemp("declared")
        for language, (name, source, _names) in DECLARED.items():
            repos[language] = build_temp_repo(tmp_path, language, seed_files={name: source})
        with boot_test_server(
            tmp_path, [repo for repo, _id in repos.values()], seed_indexes=False
        ) as handle:
            manager = handle.repo_resolver._index_manager
            try:

                def lookup(language: str, symbol: str) -> dict:
                    repo, repo_id = repos[language]
                    if handle.registry.get(repo_id).last_indexed_commit is None:
                        result = manager.sync_repository_index(repo_id)
                        assert result.action == "full_index", result.error
                    return handle.call_tool(
                        "symbol_lookup", {"repository": str(repo), "symbol": symbol}
                    )

                yield lookup
            finally:
                handle.dispatcher.shutdown()
                handle.store_registry.shutdown()


def test_table_has_every_language_that_is_on_by_default():
    rows = PluginFactory.get_plugin_availability()
    supported = {row["language"] for row in rows if row["sandbox_supported"]}
    assert supported - {"c_sharp"} == set(DECLARED)  # Another spelling of ``csharp``.


@pytest.mark.parametrize("language", DECLARED)
def test_symbol_lookup_finds_declarations_by_name(built, language):
    if language == "java" and importlib.util.find_spec("javalang") is None:
        pytest.skip("Java is on only with the `java` extra")
    name, _source, declared = DECLARED[language]
    found = {symbol: built(language, symbol) for symbol in declared}
    assert {
        symbol: (answer.get("kind"), answer.get("line")) for symbol, answer in found.items()
    } == declared
    for symbol, answer in found.items():
        # The C++ and Java plugins store qualified names, and the class of a method is added.
        assert answer["symbol"].split(".")[-1] == symbol or symbol.startswith(".")
        assert Path(answer["defined_in"]).name == name


#: More forms of files whose plugins write or split them in their own way.
MORE = {
    "view.jsx": "export const Row = () => <p>hi</p>;\nclass Grid { draw() {} }\n",
    "util.mjs": "import { Row } from './view.jsx';\nexport function helper() {}\n",
    "shape.h": "#pragma once\nnamespace ui {\nclass UI_API Oval final {\n public:\n  int area() const UI_PURE;\n"
    "};\n}\n",
    "plain.h": "struct point { int x; };\nint area(struct point p);\n",
    "long.md": "---\ntitle: Long\n---\n# Long\n\n"
    + "".join(f"## Part {n}\n\n{'many words here ' * 60}\n\n" for n in range(4))
    + "```python\nprint(1)\n```\n\n- one\n- two\n",
}

#: Everything that a build stores for a file, without row numbers, times and folders.
STORED = (
    "SELECT relative_path, language, size, hash, content_hash, metadata FROM files",
    "SELECT f.relative_path, s.name, s.kind, s.line_start, s.line_end, s.column_start, "
    "s.column_end, s.signature, s.documentation, s.metadata "
    "FROM symbols s JOIN files f ON f.id = s.file_id",
    "SELECT f.relative_path, c.chunk_id, c.content, c.content_start, c.content_end, "
    "c.line_start, c.line_end, c.node_type, c.parent_chunk_id, c.chunk_type, c.chunk_index, "
    "c.metadata, s.name FROM code_chunks c JOIN files f ON f.id = c.file_id "
    "LEFT JOIN symbols s ON s.id = c.symbol_id",
    "SELECT f.relative_path, t.content FROM fts_code t JOIN files f ON f.id = t.file_id",
)


def test_java_and_every_other_language_are_stored_the_same_without_the_sandbox(
    tmp_path, monkeypatch
):
    """With ``MCP_PLUGIN_SANDBOX_DISABLE=1`` such a build failed (#233)."""
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    files = {name: source for name, source, _names in DECLARED.values()} | MORE
    # Two of each in one folder: nothing of one file may get into the rows of the next.
    files |= {f"other_{name}": source for name, source in files.items()}
    found = {}
    for mode, disable in (("sandbox", "0"), ("plain", "1")):
        monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", disable)
        (tmp_path / mode).mkdir()
        # No worker reads plain text, so this file is in the second index only.
        serving = _server(tmp_path / mode, {**files, "notes.txt": "only a walrus\n"})
        server = next(serving)
        try:
            result = server.sync()
            assert result.action == "full_index", result.error
            with closing(sqlite3.connect(server.info().index_path)) as conn:
                # Some metadata has the folder in which the build read the file.
                rows = [
                    sorted(re.sub(r"/[^' ]*/source/", "", repr(row)) for row in conn.execute(query))
                    for query in STORED
                ]
            answers = [
                server.call(tool, **arguments)
                for tool, arguments in (
                    *(
                        ("symbol_lookup", {"symbol": name})
                        for name in ("Panel", "Grid", "Oval", "Long")
                    ),
                    *(("search_code", {"query": word}) for word in ("helper", "words", "Shape")),
                )
            ]
            text = json.dumps(answers).replace(str(tmp_path / mode), "")
        finally:
            serving.close()
        found[mode] = rows, text
    (sandbox, sandbox_answers), (plain, plain_answers) = found["sandbox"], found["plain"]
    texts = [[row for row in rows if "'notes.txt'" in row] for rows in plain]
    assert texts[0] and texts[3] and not any("'notes.txt'" in row for row in sandbox[0])
    for number, rows in enumerate(plain):
        assert [row for row in rows if row not in texts[number]] == sandbox[number]
    assert all(sandbox)
    assert plain_answers == sandbox_answers


def test_files_that_leave_with_another_sandbox_setting_are_named(tmp_path, monkeypatch, caplog):
    """Unchanged files too, and no build of either setting fails (#233)."""
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    serving = _server(tmp_path, {**PADDING, "notes.txt": "only a walrus\n"})
    server = next(serving)

    def files_after(disable: str, commit: str) -> set[str]:
        caplog.clear()
        monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", disable)
        (server.repo / commit).write_text("x = 1\n", encoding="utf-8")
        _commit(server.repo)
        result = server.sync()
        assert result.action in ("full_index", "incremental_update"), result.error
        with closing(sqlite3.connect(server.info().index_path)) as conn:
            return {name for (name,) in conn.execute("SELECT relative_path FROM files")}

    try:
        with caplog.at_level(logging.WARNING):
            assert "notes.txt" not in files_after("0", "one.py")
            assert "notes.txt" in files_after("1", "two.py")
            assert "left the index" not in caplog.text
            assert "notes.txt" not in files_after("0", "three.py")
            assert "1 file(s) left the index" in caplog.text and "notes.txt" in caplog.text
    finally:
        serving.close()


def test_a_plugin_that_does_not_load_is_not_replaced_without_the_sandbox(monkeypatch):
    """The generic plugin would store other symbols than a worker."""
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    monkeypatch.delitem(SPECIFIC_PLUGINS, "kotlin")
    module = SPECIFIC_PLUGIN_MODULES["kotlin"]
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, module, None)
        with pytest.raises(ImportError):
            PluginFactory.create_plugin("kotlin")
    assert type(PluginFactory.create_plugin("kotlin")).__module__.startswith(module)


def test_semantic_search_does_not_change_the_plugins_without_the_sandbox():
    """It replaced some by simpler ones, which no worker uses."""
    code = (
        "from mcp_server.plugins.plugin_factory import SPECIFIC_PLUGINS as plugins\n"
        "print(sorted(l for l, p in plugins.items() if 'semantic' in p.__module__.lower()))"
    )
    env = {**os.environ, "SEMANTIC_SEARCH_ENABLED": "true"}
    run = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert run.stdout.splitlines()[-1:] == ["[]"], run.stderr


@pytest.mark.parametrize(
    "language, symbol",
    [
        *(("rust", kind) for kind in ("impl_item", "struct_item", "foreign_mod_item", "mod_item")),
        *(("swift", kind) for kind in ("class_declaration", "init_declaration")),
        ("swift", "var"),  # From ``class var shared``.
        *(("kotlin", kind) for kind in ("class_declaration", "companion_object")),
        ("go", "const_declaration"),
        ("kotlin", "する"),
    ],
)
def test_node_types_and_keywords_are_no_symbols(built, language, symbol):
    assert built(language, symbol)["result"] == "not_found"


def _names(source: str, language: str) -> list[tuple[str, int]]:
    chunks = chunk_text(source, language)
    named = ChunkerAdapter().named_chunks(source, chunks, language)
    return [(name, chunk.start_line) for chunk, name, _kind in named]


def test_an_alias_does_not_hide_the_type_it_stands_for():
    source = """\
impl TryFrom<u32> for Port {
    type Error = Error;
}
trait Source { type Error = Error; }
fn run() { type Error = Error; }
pub enum Error { Bad }
type Alias = Error;
"""
    names = [("Source", 4), ("run", 5), ("Error", 6), ("Alias", 7)]
    assert _names(source, "rust") == names


#: A name that two files declare. The second file has to answer.
RIVALS = {
    "parse": (
        "lib.rs",
        "mod parse;\npub use parse::parse;\n",
        "parse.rs",
        "fn parse() {}\n",
    ),
    "LIMIT": ("a1.rs", "const LIMIT: u8 = 1;\n", "b1.rs", "struct LIMIT;\n"),
    "join": ("a2.rs", "macro_rules! join { () => {} }\n", "b2.rs", "fn join() {}\n"),
    "Inner": ("a3.rs", "fn run() { struct Inner; }\n", "b3.rs", "enum Inner {}\n"),
    "table": ("a8.rs", "static table: u8 = 1;\n", "b8.rs", "fn table() {}\n"),
    "retry": ("a4.kt", "val retry = 1\n", "b4.kt", "fun retry() {}\n"),
    "Maker": (
        "a5.kt",
        "class A {\n    companion object Maker {\n    }\n}\n",
        "b5.kt",
        "class Maker\n",
    ),
    "Local": (
        "a6.kt",
        "fun f() {\n    data class Local(val x: Int)\n}\n",
        "b6.kt",
        "class Local\n",
    ),
    # In C#, the last name in a list of base types is no property.
    "IWheel": ("a9.cs", "class Car : Base, IWheel\n{\n}\n", "b9.cs", "interface IWheel {}\n"),
    # A call is no declaration.
    "Prüfen": (
        "a10.cs",
        "class A\n{\n    void Run()\n    {\n        Prüfen();\n        await Prüfen();\n    }\n}\n",
        "b10.cs",
        "class B\n{\n    void Prüfen() {}\n}\n",
    ),
    "load": ("a7.swift", "struct B {\n    var load = 1\n}\n", "b7.swift", "func load() {}\n"),
}


def test_new_symbols_hide_no_function_and_no_outer_type(tmp_path, monkeypatch):
    """Also without a ranking: the simple dispatcher answers with the first row."""
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    files = {}
    for first, text, second, declared in RIVALS.values():
        files |= {first: text, second: declared}
    for server in _server(tmp_path, files):
        assert server.sync().action == "full_index"
        found = {name: server.call("symbol_lookup", symbol=name) for name in RIVALS}
        expected = {name: rival[2] for name, rival in RIVALS.items()}
        assert {
            name: Path(answer["defined_in"]).relative_to(server.repo).as_posix()
            for name, answer in found.items()
        } == expected
        with closing(SQLiteStore(server.info().index_path)) as store:
            rows = {name: store.get_symbol(name) for name in RIVALS}
        assert {name: [r["relative_path"] for r in found] for name, found in rows.items()} == {
            name: [path] for name, path in expected.items()
        }


UNPARSED_ACTOR = """\
public actor ZaAlias {
    typealias Key<G: Guest> = Reception.Key<G> where G.System == Cluster
    func info() {}
}
"""


def test_swift_text_search_adds_only_names_that_the_tree_lacks(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    plain = "actor Bank {}\n@propertyWrapper\nstruct Clamped {\n}\n"
    for server in _server(tmp_path, {"a.swift": UNPARSED_ACTOR, "b.swift": plain}):
        assert server.sync().action == "full_index"
        answer = server.call("symbol_lookup", symbol="ZaAlias")
        assert (answer["kind"], answer["line"]) == ("actor", 1)
        assert Path(answer["defined_in"]).name == "a.swift"
        assert server.symbols("b.swift") == [("Bank", "actor", 1), ("Clamped", "struct", 2)]


def test_swift_text_search_adds_a_name_once(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    source = f"// the actor Ghost and an actor Ghost\n{UNPARSED_ACTOR}"
    symbols = SwiftPlugin({"code": "swift"}).indexFile("a.swift", source)["symbols"]
    found = [(s["symbol"], s["line"]) for s in symbols if s["kind"] == "actor"]
    assert found == [("Ghost", 1), ("ZaAlias", 2)]


@pytest.mark.parametrize(
    "source, names",
    [
        ("fun 計算する(a: Int) {}\n", [("計算する", 1)]),
        ("class 計算する {\n    fun する計算() {}\n}\n", [("計算する", 1), ("する計算", 2)]),
        ("fun f() {\n    fun 計する() {}\n}\n", [("f", 1), ("計する", 2)]),
        ("fun größe() {}\nfun Öffnen() {}\n", [("größe", 1), ("Öffnen", 2)]),
        # Broken code: the word before the name is no part of it.
        ("fun 計算 する() {}\n", [("する", 1)]),
    ],
)
def test_kotlin_names_are_whole(source, names):
    assert _names(source, "kotlin") == names


def test_kotlin_signature_has_the_whole_name():
    source = "fun 計算する(a: Int) {}\n"
    adapter = ChunkerAdapter()
    ((chunk, name, kind),) = adapter.named_chunks(source, chunk_text(source, "kotlin"), "kotlin")
    assert adapter.chunk_to_symbol_dict(chunk, name, kind)["signature"].startswith("計算する(")


@pytest.mark.parametrize("keyword", ["class", "interface", "struct", "enum", "record"])
@pytest.mark.parametrize("name", ["Foo", "Größe"])
def test_a_csharp_type_is_no_property(keyword, name):
    source = f"\n\npublic {keyword} {name}\n{{\n}}\n"
    assert _csharp(source) == [(name, keyword, 3)]
    source = f"class A<T> : List<T>, {name}\n    where T : class,\n    {name}\n{{\n}}\n"
    assert _csharp(source) == [("A", "class", 1)]


@pytest.mark.parametrize("name", ["Foo", "Größe"])
def test_a_base_type_on_its_own_line_is_no_csharp_property(name):
    assert _csharp(f"class A\n    :\n    {name}\n{{\n}}\n") == [("A", "class", 1)]


@pytest.mark.parametrize("other", ["Text", "Größe"])
@pytest.mark.parametrize("name", ["Parser", "Prüfer"])
def test_a_csharp_type_below_a_comment_about_it_is_found(name, other):
    """``class that reads: ...`` looks like a type with base types, up to the next brace."""
    source = (
        f"// A class that\n// parses class {other}: some words\n"
        f"public sealed class {name}\n{{\n}}\n"
    )
    assert (name, "class", 3) in _csharp(source)
    assert (name, "property") not in {found[:2] for found in _csharp(source)}


def test_real_csharp_properties_stay():
    source = """\
class A { int first; }
class B
{
    int x;
    public int First { get; set; }
    public @class Group { get; set; }
    public int?   Count { get; set; }
    public Dictionary<string, int> Map { get; }
    public int Total => 1;
    int a = 1, last;
}
"""
    names = [(name, line) for name, kind, line in _csharp(source) if kind == "property"]
    assert {("Group", 6), ("Count", 7), ("Map", 8), ("Total", 9), ("last", 10)} <= set(names)


@pytest.mark.parametrize("form", ["lf", "crlf", "byte-order-mark"])
def test_csharp_names_with_other_letters_hide_no_english_name(form):
    """A match can cover the text of others, so each kind of name is searched on its own."""
    source = """\
namespace Läden {
class Größe {
    public int Amount { get; }
    public int Länge { get; }
}
class Plain {
    public int Höhe { get; }
    int größte, smallest;
    int lowest, kleinste;
}
}
"""
    text = source.replace("\n", "\r\n") if form == "crlf" else source
    found = set(_csharp("\ufeff" + text if form == "byte-order-mark" else text))
    assert {
        ("Größe", "class", 2),
        ("Amount", "property", 3),
        ("Länge", "property", 4),
        ("Plain", "class", 6),
        ("Höhe", "property", 7),
        ("größte", "field", 8),
        ("smallest", "field", 8),
        ("kleinste", "field", 9),
    } <= found
    assert not {name for name, kind, _line in found if kind == "property"} & {"Größe", "Läden"}


@pytest.mark.parametrize(
    "statement",
    [
        "var a = b as Größe;",
        "await Größe();",
        "goto case Größe;",
        "else Größe();",
        "goto Größe;",
        "var a = b is Größe;",
        "namespace Größe {\n}",
        "var a = new Größe();",
        "var a = b is not Größe;",
        "public static explicit operator Größe(int a) {\n}",
        "return Größe();",
        "throw Größe();",
        "using Größe;",
        "Größe();",
        "Größe = 1;",
    ],
)
def test_a_use_of_a_csharp_name_with_other_letters_is_no_symbol(statement):
    assert "Größe" not in {name for name, _kind, _line in _csharp(f"{{\n    {statement}\n}}\n")}


def test_csharp_names_with_other_letters_are_stored_once_after_any_type():
    source = (
        "{\n    int größte, smallest;\n    int?   Größe;\n    int*   Länge;\n    @new Höhe;\n}\n"
    )
    fields = [(name, line) for name, kind, line in _csharp(source) if kind == "field"]
    assert sorted(fields) == [
        ("Größe", 3),
        ("Höhe", 5),
        ("Länge", 4),
        ("größte", 2),
        ("smallest", 2),
    ]


def test_a_csharp_name_with_other_letters_hides_or_repeats_no_other_one():
    source = "class Größe { public int Länge { get; } int ä, ö;\n    int Höhe => ä; }\n"
    found = [(name, kind) for name, kind, _line in _csharp(source)]
    assert [name for name, kind in found if kind == "property"].count("Länge") == 1
    assert ("ä", "property") not in found
    assert found.count(("ö", "field")) == 1


def test_a_csharp_overload_that_calls_another_has_its_own_line():
    assert _csharp("{\n    int Size(int a) =>\n        Size(a, 1);\n}\n") == [("Size", "method", 2)]
    assert _csharp("// ==> text\nint Size(int a) {\n}\n") == [("Size", "method", 2)]


def test_other_letters_do_not_make_the_csharp_search_endless():
    """The sandbox stops a plugin after 30 seconds of work, and no index is built then.

    This takes about a second. It is a process of its own, because that can be stopped.
    """
    code = """if True:
        from mcp_server.plugins.csharp_plugin import type_analyzer

        def analyze(source):
            return type_analyzer.TypeAnalyzer().analyze_types(source, "a.cs")

        analyze("enum E {" + ",\\n".join(f"Größe{n}" for n in range(300)) + "}")
        # The search for English names is slow in a long table. The other one must not be.
        type_analyzer._declarations = lambda before, after, content, skip=lambda _: False: (
            type_analyzer._wide_declarations(before, after, content, skip)
        )
        numbers = ", ".join(str(n) for n in range(10000))
        found = analyze("int[] größe = {" + numbers + "}; int Ü; int[] t = {" + numbers + "};")
        assert [field["name"] for field in found["fields"]] == ["größe", "Ü"], found["fields"]
    """
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


def test_a_class_in_a_function_is_found_as_before():
    assert _names("fun run() {\n    class Local\n}\n", "kotlin") == [("run", 1), ("Local", 2)]


@pytest.mark.parametrize(
    "language, source, names",
    [
        ("rust", "struct\nfn foo() {}\n", []),
        ("rust", "struct // later\nfn foo() {}\n", []),
        ("rust", "pub struct\npub fn run() {}\n", [("run", 2)]),
        ("rust", "struct Foo\nfn run() {}\n", [("Foo", 1), ("run", 2)]),
        ("rust", "struct Foo<T {}\n", [("Foo", 1)]),
        ("rust", "struct\nFoo;\n", [("Foo", 1)]),  # Odd, but correct.
        ("swift", "struct\nfunc foo() {}\n", []),
        ("swift", "struct Foo: {\n}\n", [("Foo", 1)]),
        ("kotlin", "class\nfun foo() {}\n", []),
        ("kotlin", "class\nval x = 1\n", []),
        ("kotlin", "class\ndata class Foo(val x: Int)\n", []),
        ("kotlin", "interface class Foo\n", []),
        ("kotlin", "class Foo : {\n}\n", [("Foo", 1)]),
    ],
)
def test_unfinished_code_gives_no_wrong_name(language, source, names):
    assert _names(source, language) == names


def test_a_plugin_does_not_define_a_node_type(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.rs").write_text("// function_item\nfn hit() {}\n", encoding="utf-8")
    plugin = GenericTreeSitterPlugin({"code": "rust", "name": "Rust", "extensions": [".rs"]})
    assert plugin.file_extensions == {".rs"}
    assert plugin.getDefinition("function_item") is None


def _commit(repo: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "change"], cwd=repo, check=True)


RECORD = ("grammar_degradation", '{"version": 99}')

#: Enough other files that one change does not rebuild the whole index.
PADDING = {f"pad{n}.py": f"def pad{n}():\n    return {n}\n" for n in range(8)}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    files = {**PADDING, "m.rs": RUST, "n.swift": SWIFT, "j.kt": KOTLIN, "c.cs": CSHARP}
    files |= {"only.cs": "class Größe : Base\n{\n}\n", "only.kt": "class 計算する\n"}
    yield from _server(tmp_path, files)


def _make_old(index_path: Path, *paths: str) -> None:
    """Give these files the rows that versions before #218 wrote."""
    with closing(sqlite3.connect(index_path)) as conn, conn:
        for path in paths:
            conn.execute(
                "UPDATE files SET metadata = json_remove(metadata, '$.declared_names') "
                "WHERE relative_path = ?",
                (path,),
            )
            conn.execute(
                "UPDATE symbols SET (name, kind) = (SELECT node_type, node_type FROM code_chunks c "
                "WHERE c.symbol_id = symbols.id) WHERE file_id = (SELECT id FROM files WHERE "
                "relative_path = ?) AND id IN (SELECT symbol_id FROM code_chunks)",
                (path,),
            )


def _chunks(index_path: Path) -> list:
    with closing(sqlite3.connect(index_path)) as conn:
        return conn.execute(
            "SELECT chunk_id, node_type, content, metadata FROM code_chunks ORDER BY 1"
        ).fetchall()


def test_old_index_says_so_and_the_next_sync_repairs_only_those_files(server, monkeypatch):
    assert server.sync().action == "full_index"
    declared = {path: server.symbols(path) for path in ("m.rs", "n.swift", "j.kt")}
    chunks = _chunks(server.info().index_path)
    # The text of a declaration without a name is stored all the same.
    assert {"impl_item", "foreign_mod_item", "companion_object"} <= {row[1] for row in chunks}
    assert server.manager.recoverable_degraded_languages(server.info()) == frozenset()

    _make_old(server.info().index_path, "m.rs", "n.swift")
    answer = server.call("symbol_lookup", symbol="Draw")
    assert answer["result"] == "not_found"
    assert answer["readiness"]["state"] == "ready"
    assert answer["coverage"]["state"] == "degraded" and answer["coverage"]["recoverable"]
    assert answer["coverage"]["old_name_file_count"] == 2
    assert "mcp-index repository sync" in answer["coverage"]["remediation"]
    assert "parsed" not in answer["coverage"]["remediation"]
    assert (
        "2 Rust, Swift, Kotlin, C#, Java, Dart or C/C++" in answer["note"]
        and "grammar" not in answer["note"]
    )
    status = server.call("get_status")
    assert status["grammars"]["repositories_degraded"] == []
    response = SimpleNamespace(headers={})
    _note_coverage(response, SimpleNamespace(coverage=answer["coverage"]))
    assert json.loads(response.headers[_COVERAGE_HEADER])["old_name_file_count"] == 2
    # This is what makes a running server start the repair by itself.
    assert server.manager.recoverable_degraded_languages(server.info()) == {"rust", "swift"}

    parsed = []
    index_file = SandboxedPlugin.indexFile

    def record(self, path, content):
        parsed.append(Path(path).name)
        return index_file(self, path, content)

    monkeypatch.setattr(SandboxedPlugin, "indexFile", record)
    result = server.sync()
    assert result.action == "incremental_update", result.error
    assert sorted(parsed) == ["m.rs", "n.swift"]
    assert result.readiness["coverage"] == {"state": "complete"}
    assert {path: server.symbols(path) for path in declared} == declared
    assert _chunks(server.info().index_path) == chunks
    assert server.sync().action == "up_to_date"


def test_index_of_part_1_gets_the_csharp_and_kotlin_names_it_lacks(server, monkeypatch):
    """Its Rust, Swift and Kotlin rows have the first key, its C# rows have none."""
    assert server.sync().action == "full_index"
    paths = ("m.rs", "n.swift", "j.kt", "only.kt", "c.cs", "only.cs")
    declared = {path: server.symbols(path) for path in paths}
    with closing(sqlite3.connect(server.info().index_path)) as conn, conn:
        conn.execute("UPDATE files SET metadata = replace(metadata, '\"whole_names\"', '\"x\"')")
        conn.execute("UPDATE files SET metadata = '{}' WHERE language = 'c_sharp'")
        conn.execute("UPDATE symbols SET name = 'する' WHERE name = '計算する'")
        conn.execute(
            "DELETE FROM symbols WHERE name GLOB '*[^ -~]*' AND file_id IN "
            "(SELECT id FROM files WHERE language = 'c_sharp' OR relative_path = 'only.kt')"
        )
    assert server.symbols("only.cs") == server.symbols("only.kt") == []
    answer = server.call("symbol_lookup", symbol="Öffnen")
    assert (answer["result"], answer["readiness"]["state"]) == ("not_found", "ready")
    assert answer["coverage"]["old_name_file_count"] == 4
    assert server.manager.recoverable_degraded_languages(server.info()) == {"c_sharp", "kotlin"}

    parsed = []
    index_file = SandboxedPlugin.indexFile

    def record(self, path, content):
        parsed.append(Path(path).name)
        return index_file(self, path, content)

    monkeypatch.setattr(SandboxedPlugin, "indexFile", record)
    result = server.sync()
    assert result.action == "incremental_update", result.error
    assert sorted(parsed) == ["c.cs", "j.kt", "only.cs", "only.kt"]
    assert result.readiness["coverage"] == {"state": "complete"}
    assert {path: server.symbols(path) for path in declared} == declared
    assert server.sync().action == "up_to_date"


@pytest.mark.parametrize("obstacle", ["off", "edits", "files", "files and edits", "running build"])
def test_advice_about_old_names_says_first_what_keeps_a_sync_from_running(
    server, monkeypatch, obstacle
):
    assert server.sync().action == "full_index"
    _make_old(server.info().index_path, "m.rs")
    command = "`mcp-index repository sync`"

    def advice() -> str:
        return ReadinessClassifier.classify_registered(server.info()).coverage["remediation"]

    assert f"reads these files again. Run {command}." in advice()
    assert "by itself, but not after a failed or interrupted build." in advice()
    if obstacle == "running build":
        seen = []

        def look(stage: str) -> None:
            if stage == "before_replacement":
                seen.append(advice())

        monkeypatch.setattr(server.manager, "_rebuild_checkpoint", look)
        assert server.sync(force_full=True).action == "full_index"
        assert len(seen) == 1
        assert "Wait for it to finish" in seen[0] and command not in seen[0]
        return

    expected = []
    if "files" in obstacle:
        error = "a_plugin could not parse 6 of its 6 files (at most 5 may be published)"
        registry, repo_id = server.manager.registry, server.info().repository_id
        registry.update_staleness_reason(repo_id, "partial_index_failure")
        registry.update_last_sync_error(repo_id, error)
        expected.append("Change these files or exclude them")
    if obstacle == "off":
        (server.repo / ".mcp-index.json").write_text('{"enabled": false}', encoding="utf-8")
        expected.append("Indexing is disabled")
    if "edits" in obstacle:
        (server.repo / "pad1.py").write_text("edited = 1\n", encoding="utf-8")
        expected.append("Commit or discard tracked edits")
    if obstacle != "files":
        assert server.sync().action == "refused"
    text = advice()
    places = [text.index(part) for part in (*expected, f"Then run {command}.")]
    assert places == sorted(places) and text.count(command) == 1
    assert "A running server" not in text


@pytest.mark.parametrize("state", ["unchanged", "edited", "with imported history"])
def test_old_file_that_is_not_stored_any_more_does_not_ask_for_repairs_forever(
    server, monkeypatch, state
):
    assert server.sync().action == "full_index"
    _make_old(server.info().index_path, "m.rs")
    if state == "edited":
        (server.repo / "m.rs").write_text("struct New;\n", encoding="utf-8")
        _commit(server.repo)
    if state == "with imported history":  # Such a row is emptied, never deleted.
        with closing(sqlite3.connect(server.info().index_path)) as conn, conn:
            conn.execute(
                "UPDATE code_chunks SET chunk_id = 'history:1', symbol_id = NULL WHERE id = "
                "(SELECT min(c.id) FROM code_chunks c JOIN files f ON f.id = c.file_id "
                "WHERE f.relative_path = 'm.rs')"
            )
    admission = EnhancedDispatcher.index_admission_reason

    def refuse(self, repo_id, path, *args, **kwargs):
        return (
            "excluded" if path.name == "m.rs" else admission(self, repo_id, path, *args, **kwargs)
        )

    monkeypatch.setattr(EnhancedDispatcher, "index_admission_reason", refuse)
    result = server.sync()
    assert result.action == "incremental_update", result.error
    assert result.files_processed == 1
    assert server.symbols("m.rs") == []
    assert result.readiness["coverage"] == {"state": "complete"}
    assert server.sync().action == "up_to_date"


def test_only_live_files_with_symbols_can_have_old_names(tmp_path):
    store = SQLiteStore(str(tmp_path / "current.db"))
    repository = store.ensure_repository_row(tmp_path)
    for name in ("old.rs", "deleted.rs", "empty.rs"):
        file_id = store.store_file(repository, tmp_path / name, name, language="rust")
        if name != "empty.rs":
            store.store_symbol(file_id, "struct_item", "struct_item", 1, 1)
    store.mark_file_deleted("deleted.rs", repository)
    assert files_to_retry(store.get_coverage_marker()) == {"old.rs": "rust"}

    # A record that this version cannot read needs a full rebuild, which renews all names.
    with store._get_connection() as conn:
        conn.execute("INSERT INTO index_config(config_key, config_value) VALUES (?, ?)", RECORD)
    assert store.get_coverage_marker() == store.get_grammar_degradation()
    assert store.get_coverage_marker()["unreadable"]
    store.close()


def test_old_names_arriving_with_an_artifact_are_noticed(tmp_path):
    """The restored rows decide, not the rows that were there before."""

    def store(name: str) -> SQLiteStore:
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.rs").write_text("struct Foo;\n", encoding="utf-8")
        return SQLiteStore(str(tmp_path / f"{name}.db"))

    source, target = store("source"), store("target")
    text = (tmp_path / "source" / "a.rs").read_bytes()
    for current, name, metadata in (
        (source, "source", {}),
        (target, "target", {"declared_names": True}),
    ):
        root = tmp_path / name
        file_id = current.store_file(
            current.ensure_repository_row(
                root if current is source else current.path_resolver.repository_root
            ),
            root / "a.rs",
            "a.rs",
            language="rust",
            content_hash=hashlib.sha256(text).hexdigest(),
            metadata=metadata,
        )
        if current is source:
            current.store_symbol(file_id, "struct_item", "struct_item", 1, 1)
    assert classify_coverage(tmp_path / "target.db") == {"state": "complete"}
    target.import_artifact_rows(tmp_path / "source.db", tmp_path / "target")
    assert files_to_retry(target.get_coverage_marker()) == {"a.rs": "rust"}
    source.close()
    target.close()


def test_repair_keeps_summaries_and_embeds_only_the_old_files(runtime, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    repo, registry, repo_id, _store, manager = runtime
    for name, text in {**PADDING, "m.rs": "struct Foo;\n"}.items():
        (repo / name).write_text(text, encoding="utf-8")
    _commit(repo)
    _build_semantic_fixture(runtime, monkeypatch)

    def rows(sql: str) -> list:
        with closing(sqlite3.connect(registry.get(repo_id).index_path)) as conn:
            return conn.execute(sql).fetchall()

    summaries = "SELECT chunk_hash, summary_text FROM chunk_summaries ORDER BY 1"
    points = "SELECT chunk_id, point_id FROM semantic_points ORDER BY 1"
    before = rows(summaries), rows(points)
    _make_old(registry.get(repo_id).index_path, "m.rs")
    embedded = []
    embed = _FakeProvenanceProvider.embed_with_provenance

    def record(self, texts, input_type="document"):
        embedded.extend(texts)
        return embed(self, texts, input_type)

    monkeypatch.setattr(_FakeProvenanceProvider, "embed_with_provenance", record)
    result = manager.sync_repository_index(repo_id)
    assert result.action == "incremental_update", result.error
    assert (rows(summaries), rows(points)) == before
    assert any("m.rs" in text for text in embedded)
    assert not any("pad1" in text or "hello" in text for text in embedded)


def test_every_language_named_from_the_tree_is_marked():
    others = {"c", "c_sharp", "cpp", "csharp", "dart", "java"}
    assert set(DECLARED_NAMES_LANGUAGES) == {*_DECLARED_KINDS, *others}


def test_a_chunk_without_a_name_has_no_symbol_in_any_language():
    chunk = SimpleNamespace(
        metadata={"type": "widget_item"},
        content="widget",
        node_type="widget_item",
        byte_start=0,
        byte_end=6,
    )
    assert list(ChunkerAdapter().named_chunks("widget", [chunk], "elm")) == []
    chunk.metadata["name"] = "widget_item"
    assert [named[1:] for named in ChunkerAdapter().named_chunks("widget", [chunk], "elm")] == [
        ("widget_item", "widget_item")
    ]


def test_note_names_both_gaps():
    note = coverage_note({"incomplete_file_count": 1, "old_name_file_count": 3})
    assert (
        "1 file(s) could not be parsed" in note
        and "3 Rust, Swift, Kotlin, C#, Java, Dart or C/C++" in note
    )
