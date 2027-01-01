"""Symbols have the name their source declares, never a syntax node type (#218)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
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
from mcp_server.plugins.generic_treesitter_plugin import GenericTreeSitterPlugin
from mcp_server.plugins.plugin_factory import PluginFactory
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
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
    # C# members still get wrong lines and extra entries: part 2 of #218.
    "csharp": ("c.cs", "public class Invoice\n{\n}\n", {"Invoice": ("class", 1)}),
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


@pytest.mark.parametrize(
    "language, symbol",
    [
        *(("rust", kind) for kind in ("impl_item", "struct_item", "foreign_mod_item", "mod_item")),
        *(("swift", kind) for kind in ("class_declaration", "init_declaration")),
        ("swift", "var"),  # From ``class var shared``.
        *(("kotlin", kind) for kind in ("class_declaration", "companion_object")),
        ("go", "const_declaration"),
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
    files = {**PADDING, "m.rs": RUST, "n.swift": SWIFT, "j.kt": KOTLIN}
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
    assert "2 Rust, Swift or Kotlin" in answer["note"] and "grammar" not in answer["note"]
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
    assert set(DECLARED_NAMES_LANGUAGES) == set(_DECLARED_KINDS)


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
    assert "1 file(s) could not be parsed" in note and "3 Rust, Swift or Kotlin" in note
