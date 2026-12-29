"""Symbols stay exact when a file holds characters that need several UTF-8 bytes."""

from __future__ import annotations

from pathlib import Path

import pytest
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from mcp_server.plugins.cpp_plugin import Plugin as CppPlugin
from mcp_server.plugins.plugin_factory import PluginFactory
from mcp_server.plugins.typescript_plugin import Plugin as TypeScriptPlugin
from mcp_server.plugins.typescript_plugin.declaration_handler import DeclarationHandler
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.utils.treesitter_wrapper import source_lines
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo

# WIDE goes into comments and strings, ID into names.
SOURCES = {
    "javascript": (
        "a.js",
        """// WIDE
function taID(aID, b) { return 'WIDE'; }
/** WIDE */
class BoID { adID(x) {} }
const arID = (y) => y;
function after(x) {}
""",
        [
            ("taID", 2, "function taID(aID, b)"),
            ("BoID", 4, "class BoID"),
            ("BoID.adID", 4, "adID(x)"),
            ("arID", 5, "const arID = (y) => {}"),
            ("after", 6, "function after(x)"),
        ],
    ),
    "typescript": (
        "a.ts",
        """// WIDE
/** WIDE */
function taID(aID: string, b?: number): string { return 'WIDE'; }
class BoID { adID(x: number): void {} }
interface FaID { naID: string }
function after(x: string) {}
""",
        [
            ("taID", 3, "function taID (aID: string, b?: number) : string"),
            ("BoID", 4, "class BoID"),
            ("BoID.adID", 4, "adID (x: number) : void"),
            ("FaID", 5, "interface FaID"),
            ("after", 6, "function after (x: string) : any"),
        ],
    ),
    "cpp": (
        "a.cpp",
        """// WIDE
int taID(int aID) { const char* s = "WIDE"; return aID; }
template <typename TID> class BoID { int adID(int x) { return x; } };
enum CoID { Red };
int after(int x) { return x; }
""",
        [
            ("taID", 2, "int taID(int aID)"),
            ("BoID", 3, "template<typename TID> class BoID"),
            ("BoID::adID", 3, "int adID(int x)"),
            ("CoID", 4, "enum CoID"),
            ("CoID::Red", 4, "Red"),
            ("after", 5, "int after(int x)"),
        ],
    ),
    "html": (
        "a.html",
        """<p>WIDE</p>
<div id="idID" class="clID" data-x="WIDE">WIDE</div>
<b id="after"></b>
""",
        [
            ("#idID", 2, '<div id="idID">'),
            (".clID", 2, '<div class="clID">'),
            ("[data-x]", 2, 'data-x="WIDE"'),
            ("#after", 3, '<b id="after">'),
        ],
    ),
    "css": (
        "a.css",
        """/* WIDE */
.clID { content: "WIDE"; }
@keyframes kfID { from { top: 0 } }
.after { top: 0 }
""",
        [
            (".clID", 2, ".clID { }"),
            ("@keyframes kfID", 3, "@keyframes kfID { }"),
            (".after", 4, ".after { }"),
        ],
    ),
}
WIDE = {"two-byte": ("é", "é"), "three-byte": ("€", "名"), "four-byte": ("🎉", "𝒳")}


def _wide(text: str, language: str, size: str) -> str:
    text_char, name_char = WIDE[size]
    if language == "css" and size != "two-byte":
        name_char = "é"  # The CSS grammar accepts no wider character in a name.
    return text.replace("WIDE", text_char).replace("ID", name_char)


@pytest.fixture(scope="module", params=SOURCES)
def sandboxed(request):
    """The plugin as an index build gets it: in its worker process."""
    plugin = PluginFactory.create_plugin(request.param, None, False)
    yield request.param, plugin
    plugin.close()


@pytest.mark.parametrize("form", ["lf", "crlf", "byte-order-mark"])
@pytest.mark.parametrize("size", WIDE)
def test_symbols_are_exact(sandboxed, size, form):
    language, plugin = sandboxed
    name, source, expected = SOURCES[language]
    source = _wide(source, language, size)
    if form == "crlf":
        source = source.replace("\n", "\r\n")
    elif form == "byte-order-mark":
        source = "\ufeff" + source

    symbols = plugin.indexFile(name, source)["symbols"]

    assert [(s["symbol"], s["line"], s["signature"]) for s in symbols] == [
        (_wide(symbol, language, size), line, _wide(signature, language, size))
        for symbol, line, signature in expected
    ]


def test_index_build_stores_exact_symbols_and_ranges(tmp_path):
    files = {}
    for language, (name, source, _) in SOURCES.items():
        text = _wide(source, language, "three-byte").replace("€", "é€🎉")
        files[name] = "\ufeff" + text.replace("\n", "\r\n")
    repo, repo_id = build_temp_repo(tmp_path, "wide", seed_files=files)

    with boot_test_server(tmp_path, [repo], seed_indexes=False) as server:
        manager = GitAwareIndexManager(
            server.registry, server.dispatcher, server.repo_resolver, server.store_registry
        )
        built = manager.rebuild_repository_index(repo_id)
        assert (built.action, built.error) == ("full_index", None)

        found = server.call_tool("symbol_lookup", {"repository": str(repo), "symbol": "Fa名"})
        assert (Path(found["defined_in"]).name, found["line"]) == ("a.ts", 5)

        with server.store_registry.get(repo_id)._get_connection() as conn:
            symbols = conn.execute(
                "SELECT f.relative_path, s.name, s.line_start, s.signature "
                "FROM symbols s JOIN files f ON f.id = s.file_id ORDER BY s.id"
            ).fetchall()
            chunks = conn.execute(
                "SELECT f.relative_path, c.content, c.content_start, c.content_end, c.line_start "
                "FROM code_chunks c JOIN files f ON f.id = c.file_id"
            ).fetchall()

    for language, (name, _, expected) in SOURCES.items():
        assert [tuple(row)[1:] for row in symbols if row[0] == name] == [
            (
                _wide(symbol, language, "three-byte"),
                line,
                _wide(signature, language, "three-byte").replace("€", "é€🎉"),
            )
            for symbol, line, signature in expected
        ]

    assert {row[0] for row in chunks} >= {"a.js", "a.ts", "a.cpp"}
    for name, content, start, end, line in chunks:
        # The indexer reads files with universal newlines.
        stored = files[name].replace("\r\n", "\n").encode("utf-8")
        assert stored[start:end].decode("utf-8") == content
        assert stored[:start].count(b"\n") + 1 == line


@pytest.mark.parametrize("separator", ["\u2028", "\x85", "\f"])
def test_doc_comment_comes_from_the_right_line(separator):
    """These characters end a line for ``str.splitlines`` but not for tree-sitter."""
    source = f"// a{separator}b\n\n\n/** Doc of f. */\nfunction f(): void {{}}\n"

    (symbol,) = TypeScriptPlugin().indexFile("a.ts", source)["symbols"]

    assert (symbol["line"], symbol["doc"]) == (5, "/** Doc of f. */")


@pytest.mark.parametrize("text", ["", "a", "a\n", "a\r\nb\n\n", "\n"])
def test_source_lines_match_splitlines_for_plain_text(text):
    assert source_lines(text) == text.splitlines()


def test_template_column_counts_characters():
    (template,) = (
        CppPlugin().parse_templates("/* é€🎉 */ template <typename T> class B {};\n").value
    )

    assert (template.symbol, template.column) == ("B", 10)


def test_optional_declaration_property():
    source = "/* é€🎉 */\ninterface Fa { 名?: string; b: number }\n"
    root = Parser(get_language("typescript")).parse(source.encode("utf-8")).root_node

    declarations = DeclarationHandler().parse_declaration_file(Path("a.d.ts"), source, root)

    (interface,) = declarations["interfaces"]
    assert interface["name"] == "Fa"
    assert [(p["name"], p["optional"]) for p in interface["properties"]] == [
        ("名", True),
        ("b", False),
    ]
