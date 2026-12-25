"""Controlled role decisions over real SQLite, Python and raw MCP STDIO."""

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from jsonschema import validate

from mcp_server.cli import stdio_runner
from mcp_server.client import build_search_options, execute_search_service
from mcp_server.client_types import ClientSearchOptions
from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher import EnhancedDispatcher
from mcp_server.dispatcher.protocol import RoleRequest
from mcp_server.indexing.decision_policy import ROLE_LAYOUT, RoleFixture
from mcp_server.plugins.plugin_set_registry import PluginSetRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.test_mcp2_stdio_wire import MODERN_META, _connected

QUERY = "make_widget"
FILES = {
    "defines": ("lib.py", 3, "def make_widget(): pass"),
    "calls": ("use.py", 7, "return make_widget()"),
    "tests": ("test_lib.py", 11, "assert make_widget()"),
    "config": ("config.yaml", 5, "factory: make_widget"),
}


@pytest.fixture
def search(tmp_path: Path, sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "commercial")
    monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "1")
    monkeypatch.setenv("MCP_ROLE_DECISIONS", "enforce")
    monkeypatch.setenv("MCP_ROLE_DECISION_PROVIDER", "typesafeai")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    calls = []

    async def predict(state: str) -> dict:
        data = json.loads(state)
        calls.append(data)
        return {
            key: {"relevance": 0.98 if slot["relative_path"] == FILES[data["role"]][0] else 0.1}
            for key, slot in data["slots"].items()
        }

    repo = sqlite_store.create_repository(str(tmp_path), "fixture")
    for role, (name, line, content) in FILES.items():
        file_id = sqlite_store.store_file(repo, tmp_path / name, name, language="python")
        symbol = None
        if role == "defines":
            symbol = sqlite_store.store_symbol(
                file_id, QUERY, "function", line, line, signature=content
            )
        sqlite_store.store_chunk(
            file_id, content, 0, len(content), line, line, name, name, name, symbol_id=symbol
        )
        sqlite_store._refresh_fts_code_for_file(file_id)

    ctx = RepoContext("fixture", sqlite_store, tmp_path, "main", SimpleNamespace(path=tmp_path))
    plugins = PluginSetRegistry()
    plugins._cache[ctx.repo_id] = []
    dispatcher = EnhancedDispatcher(
        [],
        plugin_set_registry=plugins,
        semantic_search_enabled=False,
        reranker_type="role-decision",
        role_fixture=RoleFixture(ROLE_LAYOUT, {1: 0.9, 4: 0.9}, predict),
    )
    resolver = SimpleNamespace(classify=lambda path: None, resolve=lambda path: ctx)
    for key, value in {
        "_gate": None,
        "_repo_resolver": resolver,
        "dispatcher": dispatcher,
        "sqlite_store": None,
        "_lazy_summarizer": None,
        "initialization_error": None,
    }.items():
        monkeypatch.setattr(stdio_runner, key, value)
    return SimpleNamespace(dispatcher=dispatcher, repo_resolver=resolver, ctx=ctx, calls=calls)


async def test_wire_orders_roles(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _connected(raw_stdio=True) as (wire, _):
        tool = next(
            t for t in (await wire.result("tools/list"))["tools"] if t["name"] == "search_code"
        )
        assert tool["inputSchema"]["properties"]["role"]["enum"] == list(FILES)

        async def call(**kwargs: Any) -> dict:
            reply = await wire.result(
                "tools/call",
                {"name": "search_code", "arguments": {"query": QUERY, "limit": 4, **kwargs}},
            )
            assert not reply.get("isError"), reply
            payload = reply["structuredContent"]
            validate(payload, tool["outputSchema"])
            return payload

        baseline = await call()
        assert len(baseline["results"]) == 1
        assert "rerank" not in baseline and not search.calls
        expected = None
        for role, (name, line, _) in FILES.items():
            payload = await call(role=role)
            hits = payload["results"]
            assert (Path(hits[0]["file"]).name, hits[0]["line"]) == (name, line), payload
            assert len(hits) == 4 and baseline["results"][0] in hits
            assert payload["rerank"]["attempted_count"] == 1
            assert payload["rerank"]["provider"] == "jev"
            private = {
                "candidate_id",
                "relative_path",
                "_rerank_doc",
                "relevance",
                "_selected_chunk",
            }
            assert not private & set().union(*(hit.keys() for hit in hits))
            ordered = sorted(hits, key=lambda x: x["file"])
            if expected is None:
                expected = ordered
            assert ordered == expected
        assert [call["role"] for call in search.calls] == list(FILES)
        assert all(c["query"] == QUERY and len(c["slots"]) == 4 for c in search.calls)
        monkeypatch.setenv("MCP_ROLE_DECISIONS", "shadow")
        shadow = await call(role="calls")
        assert shadow["results"] == baseline["results"]
        assert not shadow["rerank"]["reordered"]
        assert len(search.calls) == 5
        monkeypatch.setenv("MCP_ROLE_DECISIONS", "off")
        assert (await call(role="tests"))["results"] == baseline["results"]
        assert await call() == baseline
        assert len(search.calls) == 5


async def wire_search(*, modern: bool = False, **kwargs: Any) -> dict:
    meta = {"_meta": MODERN_META} if modern else {}
    async with _connected(None if modern else "2025-11-25", raw_stdio=True) as (wire, _):
        if modern:
            await wire.result("server/discover", meta)
        reply = await wire.result(
            "tools/call", {**meta, "name": "search_code", "arguments": {"query": QUERY, **kwargs}}
        )
        assert not reply.get("isError"), reply
        return reply["structuredContent"]


@pytest.mark.parametrize("failure", [0, 2, "incompatible"])
async def test_optional_metadata_preserves_ranked_hits(
    search: Any, monkeypatch: pytest.MonkeyPatch, caplog: Any, failure: int | str
) -> None:
    from mcp_server.indexing.source_metadata import build_source_metadata
    from mcp_server.storage.sqlite_store import CHUNK_SCHEME_MARKER_KEY

    store = search.ctx.sqlite_store
    options = {"limit": 4, "include_source_metadata": True}
    metadata = build_source_metadata(
        [dict(source_type="friction", category="todo", line=1, description="check", pattern="TODO")]
    )
    with store._get_connection() as conn:
        conn.execute(
            "UPDATE code_chunks SET metadata = ?",
            (json.dumps({"source_metadata": metadata, "other": "private-unselected"}),),
        )
        if failure == "incompatible":
            store._set_config(conn, CHUNK_SCHEME_MARKER_KEY, "incompatible")
    baseline = run_search(search, None, **options)
    assert len(baseline.results) == 1
    if isinstance(failure, int):
        expected = run_search(search, limit=4).results
        assert len(expected) == 4 and expected[1].file == baseline.results[0].file
        assert baseline.results[0].source_metadata == metadata
        original = store.find_chunk_at_line

        def lookup(file: str, line: int, *, selected: tuple[int, str]) -> Any:
            if file == expected[failure].file:
                raise sqlite3.OperationalError("database is locked: private-lock-detail")
            return original(file, line, selected=selected)

        monkeypatch.setattr(store, "find_chunk_at_line", lookup)

    result = run_search(search, **options)
    payload = await wire_search(role="tests", **options)
    assert baseline.results[0] in result.results
    assert [(h["file"], h["line"]) for h in payload["results"]] == [
        (h.file, h.line) for h in result.results
    ]
    assert (
        result.rerank["returned_count"]
        == payload["rerank"]["returned_count"]
        == len(result.results)
    )
    if isinstance(failure, int):
        assert [(h.file, h.line) for h in result.results] == [(h.file, h.line) for h in expected]
        for diag in (result.rerank, payload["rerank"]):
            assert diag["returned_count"] == diag["candidate_count"] == 4
            assert diag["reordered"] and diag["attempted_count"] == 1
    for i, (hit, raw) in enumerate(zip(result.results, payload["results"], strict=True)):
        wanted = metadata if isinstance(failure, int) and i != failure else None
        assert hit.source_metadata == raw.get("source_metadata") == wanted
    for value in ("private-lock-detail", "private-unselected"):
        assert value not in caplog.text + str(result) + str(payload) + str(search.calls)


def test_metadata_cancellation_propagates(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def cancel(file: str, line: int, *, selected: tuple[int, str]) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(search.ctx.sqlite_store, "find_chunk_at_line", cancel)
    with pytest.raises(asyncio.CancelledError):
        run_search(search, include_source_metadata=True)


def run_search(
    search: Any,
    role: str | None = "tests",
    *,
    query: str = QUERY,
    request: RoleRequest | None = None,
    **kwargs: Any,
) -> Any:
    return execute_search_service(
        dispatcher=search.dispatcher,
        repo_resolver=search.repo_resolver,
        options=build_search_options(query=query, role=role, **kwargs),
        role_request=request,
    )


@pytest.fixture
def index_python(search: Any, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    import ast

    def shard(path: Path, source: str, root: Path) -> dict:
        return {
            "symbols": [
                dict(
                    name=node.name,
                    kind="function",
                    line_start=node.lineno,
                    line_end=node.end_lineno,
                )
                for node in ast.parse(source).body
                if isinstance(node, ast.FunctionDef)
            ]
        }

    def index(name: str, source: str) -> None:
        path = search.ctx.workspace_root / name
        path.write_text(source)
        indexed = search.dispatcher.index_file(search.ctx, path, do_semantic=False)
        assert not indexed.error, indexed

    monkeypatch.setattr(search.dispatcher, "_build_exact_bounded_python_shard", shard)
    return index


async def test_same_file_caller_uses_its_own_span(
    search: Any, index_python: Callable[[str, str], None]
) -> None:
    query = "make_gadget"
    index_python(
        "together.py",
        "def make_gadget():\n    return 1\n\n"
        "def caller():\n    return make_gadget()  # TODO: exercise caller\n\n"
        "def private_other():\n    return make_gadget_extra()\n",
    )

    async def predict(state: str) -> dict:
        slot = json.loads(state)["slots"]["slot_1"]
        search.calls.append(slot)
        return {"slot_1": {"relevance": 1.0 if slot["line_start"] == 4 else 0.0}}

    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, {1: 0.9}, predict)
    store = search.ctx.sqlite_store
    chunks = store.get_chunks_for_file(store.get_file_id_by_path("together.py"))
    assert [(c["line_start"], c["line_end"]) for c in chunks] == [(1, 2), (4, 5), (7, 8)]
    options = {"query": query, "include_source_metadata": True}
    baseline = run_search(search, None, limit=2, **options)
    assert len(baseline.results) == 1 and baseline.results[0].line == 1
    for limit in (1, 2, 3):
        search.calls.clear()
        result = run_search(search, "calls", limit=limit, **options)
        payload = await wire_search(role="calls", limit=limit, **options)
        assert result.results[-1] == baseline.results[0]
        lines = [1] if limit == 1 else [4, 1]
        assert [h.line for h in result.results] == [h["line"] for h in payload["results"]] == lines
        assert result.rerank["attempted_count"] == len(lines)
        assert payload["rerank"]["attempted_count"] == len(lines)
        assert [slot["line_start"] for slot in search.calls] == sorted(lines) * 2
        if limit > 1:
            hit, raw = result.results[0], payload["results"][0]
            assert hit.symbol == raw["symbol"] == "caller"
            assert hit.line_end == raw["line_end"] == 5
            assert hit.snippet == raw["snippet"] == chunks[1]["content"]
            assert hit.source_metadata == raw["source_metadata"]
            assert hit.source_metadata["records"][0]["line"] == 5
            assert search.calls[1]["snippet"] == search.calls[3]["snippet"] == hit.snippet
        assert "private_other" not in str(search.calls) + str(payload)
    assert run_search(search, None, limit=3, **options).results == baseline.results


@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("callers", [0, 1, 2])
async def test_cross_file_identifier_spans(
    search: Any, index_python: Callable[[str, str], None], modern: bool, callers: int
) -> None:
    index_python("libchart.py", "def build_chart():\n    return 123\n")
    miss = "def draw_extra():\n    return build_chart_extra()  # TODO: legacy"
    spans = [
        "def draw():\n    return build_chart()  # TODO: current",
        "def redraw():\n    return build_chart()  # TODO: refresh",
    ][:callers]
    index_python("display.py", "\n\n".join([miss, *spans]) + "\n")

    async def predict(state: str) -> dict:
        slot = json.loads(state)["slots"]["slot_1"]
        search.calls.append(slot)
        return {"slot_1": {"relevance": float("return build_chart()" in slot["snippet"])}}

    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, {1: 0.9}, predict)
    opts = dict(query="build_chart", include_source_metadata=True)
    baseline = run_search(search, None, limit=4, **opts).results
    raw_base = (await wire_search(modern=modern, limit=4, **opts))["results"]
    assert len(baseline) == len(raw_base) == 1 and not search.calls
    for limit in (1, 2, 4):
        search.calls.clear()
        hits = run_search(search, "calls", limit=limit, **opts).results
        raw = (await wire_search(modern=modern, role="calls", limit=limit, **opts))["results"]
        selected = spans[: limit - 1]
        assert len(hits) == len(raw) == 1 + len(selected)
        assert hits[-1:] == baseline and raw[-1:] == raw_base
        assert "legacy" not in str(search.calls) + str(hits) + str(raw)
        assert len(search.calls) == 2 * len(hits)
        for i, snippet in enumerate(selected):
            start = 4 + 3 * i
            hit, item = hits[i], raw[i]
            assert hit.line == item["line"] == start
            assert hit.line_end == item["line_end"] == start + 1
            assert hit.snippet == item["snippet"] == snippet
            assert hit.source_metadata == item["source_metadata"]
            assert hit.source_metadata["records"][0]["line"] == start + 1
            for slot in search.calls[i + 1 :: len(hits)]:
                assert slot == dict(
                    relative_path="display.py",
                    snippet=snippet,
                    line_start=start,
                    line_end=start + 1,
                )


@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("case", ["draw_chart.py", "draw%chart.py", "method", "methods"])
async def test_python_plugin_caller_evidence(
    search: Any, monkeypatch: pytest.MonkeyPatch, modern: bool, case: str
) -> None:
    from mcp_server.plugins.python_plugin.plugin import Plugin

    plugin = Plugin(preindex=False)
    plugin.bind(search.ctx)
    monkeypatch.setattr(search.dispatcher, "_admission_plugins", [plugin])
    monkeypatch.setattr(search.dispatcher, "_legacy_plugins", [plugin])

    def index(name: str, source: str) -> None:
        path = search.ctx.workspace_root / name
        path.write_text(source)
        result = search.dispatcher.index_file(search.ctx, path, do_semantic=False)
        assert not result.error, result

    index("libchart.py", "def build_chart():\n    return 123\n")
    if case.endswith(".py"):
        name = case
        index("draw-chart.py", "def old():\n    return build_chart_extra()  # TODO: legacy\n")
        index(name, "def draw():\n    setup()\n    return build_chart()  # TODO: current\n")
        expected = [(1, 3, "current")]
    else:
        name = "display.py"
        source = (
            "class Renderer:\n"
            "    def old(self):\n        return build_chart_extra()  # TODO: legacy\n\n"
            "    def draw(self):\n        return build_chart()  # TODO: current\n"
        )
        expected = [(5, 6, "current")]
        if case == "methods":
            source += "\n    def redraw(self):\n        return build_chart()  # TODO: refresh\n"
            expected.append((8, 9, "refresh"))
        index(name, source)

    async def predict(state: str) -> dict:
        slot = json.loads(state)["slots"]["slot_1"]
        search.calls.append(slot)
        return {"slot_1": {"relevance": float("return build_chart()" in slot["snippet"])}}

    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, {1: 0.9}, predict)
    opts = dict(query="build_chart", include_source_metadata=True)
    baseline = run_search(search, None, limit=4, **opts).results
    raw_base = (await wire_search(modern=modern, limit=4, **opts))["results"]
    assert len(baseline) == len(raw_base) == 1 and not search.calls
    for limit in (1, 2, 4):
        search.calls.clear()
        hits = run_search(search, "calls", limit=limit, **opts).results
        raw = (await wire_search(modern=modern, role="calls", limit=limit, **opts))["results"]
        selected = expected[: limit - 1]
        assert len(hits) == len(raw) == 1 + len(selected)
        assert hits[-1:] == baseline and raw[-1:] == raw_base
        assert search.calls[: len(hits)] == search.calls[len(hits) :]
        assert len(search.calls) == 2 * len(hits)
        for i, (start, end, todo) in enumerate(selected):
            hit, item = hits[i], raw[i]
            assert hit.line == item["line"] == start
            assert hit.line_end == item["line_end"] == end
            assert hit.snippet == item["snippet"]
            assert hit.source_metadata == item["source_metadata"]
            assert [(r["line"], r["description"]) for r in hit.source_metadata["records"]] == [
                (end, todo)
            ]
            assert search.calls[i + 1] == dict(
                relative_path=name, line_start=start, line_end=end, snippet=hit.snippet
            )
        for value in ("legacy", "build_chart_extra", "class Renderer", "_selected_chunk"):
            assert value not in str(search.calls) + str(hits) + str(raw)


@pytest.mark.parametrize("owner", ["selected", "ambiguous", "chunkless", "missing"])
async def test_legacy_fts_evidence_ownership(
    search: Any, index_python: Callable[[str, str], None], owner: str
) -> None:
    index_python("libchart.py", "def build_chart():\n    return 123\n")
    store = search.ctx.sqlite_store
    root = search.ctx.workspace_root
    repo = store.get_repository(str(root))["id"]
    name = "draw.py"
    other = store.store_file(repo, root / "other" / name, "other/draw.py")
    foreign = "build_chart_extra()  # TODO: foreign"
    store.store_chunk(other, foreign, 0, len(foreign), 2, 2, "other", "other", "other")
    text = "def draw():\n    return build_chart()  # TODO: current"
    if owner != "missing":
        file_id = store.store_file(repo, name, name)
        if owner in {"selected", "ambiguous"}:
            # An unrelated, shorter chunk also covers the selected start line.
            store.store_chunk(file_id, foreign, 0, len(foreign), 1, 1, "short", "short", name)
            store.store_chunk(file_id, text, 0, len(text), 1, 2, "right", "right", name)
        if owner == "ambiguous":
            second = store.create_repository(str(root / "second"), "second")
            store.store_file(second, root / "second" / name, name)
    with store._get_connection() as conn:
        conn.execute("INSERT INTO fts_code(content, file_id) VALUES (?, ?)", (text, name))
    opts = dict(query="build_chart", limit=4, include_source_metadata=True)
    hits = run_search(search, "calls", **opts).results
    raw = (await wire_search(role="calls", **opts))["results"]
    assert len(hits) == len(raw) == (1 if owner == "ambiguous" else 2)
    assert "foreign" not in str(search.calls) + str(hits) + str(raw)
    if owner == "selected":
        assert hits[1].source_metadata == raw[1]["source_metadata"]
        assert hits[1].source_metadata["records"][0]["description"] == "current"
    elif owner != "ambiguous":
        assert hits[1].snippet == raw[1]["snippet"] == text.splitlines()[1]
        assert hits[1].source_metadata is None and "source_metadata" not in raw[1]


async def test_role_symbol_expansion_uses_published_fts(
    search: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = search.ctx.sqlite_store
    with store._get_connection() as conn:
        conn.execute("CREATE VIRTUAL TABLE bm25_content USING fts5(filepath, content)")
        conn.execute("INSERT INTO bm25_content VALUES (?, ?)", ("obsolete.py", "make_widget()"))
    payload = await wire_search(role="calls", limit=5)
    assert {Path(hit["file"]).name for hit in payload["results"]} == {
        name for name, _, _ in FILES.values()
    }
    assert payload["rerank"]["attempted_count"] == len(search.calls) == 1
    assert "obsolete.py" not in str(search.calls)
    monkeypatch.delenv("MCP_ROLE_DECISIONS")
    default = await wire_search(role="calls", limit=5)
    assert default["results"] == (await wire_search(limit=5))["results"]
    assert default["rerank"]["error"] == "off"
    assert len(search.calls) == 1


def test_role_symbol_expansion_uses_the_matching_rendering(search: Any) -> None:
    store = search.ctx.sqlite_store
    root = search.ctx.workspace_root
    repo = store.get_repository(str(root))["id"]
    name = "combined.py"
    file_id = store.store_file(repo, root / name, name, language="python")
    decoy = "make_widget()  # stale source"
    note = "make_widget()  # retained note"
    store.store_chunk(file_id, decoy, 0, len(decoy), 1, 1, "decoy", "decoy", name)
    store.store_chunk(
        file_id, note, 0, len(note), 41, 41, "note", "note", name, chunk_type="document"
    )
    store._refresh_fts_code_for_file(file_id, source="current_source = True")

    result = run_search(search, "calls", limit=6)
    (hit,) = [hit for hit in result.results if Path(hit.file).name == name]
    assert (hit.line, hit.line_end, hit.snippet) == (41, 41, note)
    assert "stale source" not in json.dumps(search.calls)


@pytest.mark.parametrize("match", ["note", "source", "both"])
def test_shared_path_keeps_role_evidence_on_its_own_rendering(search: Any, match: str) -> None:
    store = search.ctx.sqlite_store
    root = search.ctx.workspace_root
    name = "shared.py"
    file_id = store.store_file(store.get_repository(str(root))["id"], root / name, name)
    note = "unrelated note" if match == "source" else "make_widget()"
    store.store_chunk(
        file_id, note, 0, len(note), 1, 1, "note", "note", name, chunk_type="document"
    )
    source = "header\nmake_widget()  # source"
    if match == "note":
        source = "def private_other(): pass"
        symbol = store.store_symbol(file_id, "private_other", "function", 1, 1)
        store.store_chunk(
            file_id, source, 0, len(source), 1, 1, "src", "src", name, symbol_id=symbol
        )
    store._refresh_fts_code_for_file(file_id, source=source)

    results = run_search(search, "calls", limit=6).results
    hits = [hit for hit in results if Path(hit.file).name == name]
    expected = []
    if match != "source":
        expected.append((1, note))
    if match != "note":
        expected.append((2, "make_widget()  # source"))
    assert sorted((hit.line, hit.snippet) for hit in hits) == expected
    assert all(hit.symbol is None for hit in hits)
    assert "private_other" not in str(search.calls)


def test_unchunked_identifier_skips_only_the_selected_definition(search: Any) -> None:
    store = search.ctx.sqlite_store
    content = "def make_widget():\n    return make_widget()\nmake_widget()"
    (hit,) = store.find_identifier_chunks(
        "standalone.py", QUERY, {(1, 2)}, 1, unchunked_content=content
    )
    assert (hit["line"], hit["snippet"]) == (3, "make_widget()")


def test_numeric_fts_reference_cannot_expand_under_another_path(search: Any) -> None:
    store = search.ctx.sqlite_store
    root = search.ctx.workspace_root
    repo = store.get_repository(str(root))["id"]
    # The legacy path join also matches a filename equal to the caller's file id.
    alias = str(store.get_file_id_by_path("use.py"))
    store.store_file(repo, root / alias, alias)
    hits = run_search(search, "calls", limit=5).results
    assert [Path(hit.file).name for hit in hits].count("use.py") == 1
    assert len(hits) == 4
    assert all(
        slot["relative_path"] != alias for call in search.calls for slot in call["slots"].values()
    )


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("legacy_path", [False, True])
async def test_identifier_fallback_requires_absent_chunks_and_exact_text(
    search: Any, index_python: Callable[[str, str], None], chunked: bool, legacy_path: bool
) -> None:
    index_python("libchart.py", "def build_chart():\n    return 123\n")
    store = search.ctx.sqlite_store
    repo = store.get_repository(str(search.ctx.workspace_root))["id"]
    for name, content in [
        ("draw.py", "private_line()\nbuild_chart()\n"),
        ("near.py", "build_chart_extra()\n"),
    ]:
        file_id = store.store_file(repo, search.ctx.workspace_root / name, name, language="python")
        if chunked:
            # Stale FTS text cannot replace a nonmatching indexed span.
            store.store_chunk(file_id, "unrelated()", 0, 11, 1, 1, name, name, name)
        with store._get_connection() as conn:
            conn.execute(
                "INSERT INTO fts_code(content, file_id) VALUES (?, ?)",
                (content, name if legacy_path else file_id),
            )
    opts = dict(query="build_chart", limit=4)
    hits = run_search(search, "calls", **opts).results
    raw = (await wire_search(role="calls", **opts))["results"]
    assert len(hits) == len(raw) == (1 if chunked else 2)
    if not chunked:
        assert hits[1].line == raw[1]["line"] == 2
        assert hits[1].snippet == raw[1]["snippet"] == "build_chart()"
    for value in ("private_line", "unrelated", "build_chart_extra"):
        assert value not in str(search.calls) + str(hits) + str(raw)


async def test_invalid_roles_never_dispatch(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        pytest.fail("invalid role reached dispatcher")

    monkeypatch.setattr(search.dispatcher, "search", fail)
    async with _connected(raw_stdio=True) as (wire, _):
        for role in ("", "Tests", " tests", "private-value", 1, [], {}, False, None):
            reply = await wire.result(
                "tools/call", {"name": "search_code", "arguments": {"query": QUERY, "role": role}}
            )
            assert reply["isError"] and "private-value" not in str(reply)
            if role is not None:
                with pytest.raises(ValueError, match="role"):
                    ClientSearchOptions(query=QUERY, role=role)
        options = ClientSearchOptions(query=QUERY)
        object.__setattr__(options, "role", "invalid")
        with pytest.raises(ValueError, match="role"):
            execute_search_service(
                dispatcher=search.dispatcher, repo_resolver=None, ctx=search.ctx, options=options
            )


async def test_concurrent_roles(search: Any) -> None:
    barrier = threading.Barrier(2)
    original = search.dispatcher._role_fixture

    async def overlap(state: str) -> dict:
        barrier.wait(timeout=2)
        return await original.predict(state)

    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, original.thresholds, overlap)
    results = await asyncio.gather(
        *(asyncio.to_thread(run_search, search, role) for role in ("calls", "config"))
    )
    assert [Path(r.results[0].file).name for r in results] == ["use.py", "config.yaml"]
    assert len(search.calls) == 2
    assert all(r.rerank["attempted_count"] == 1 and r.rerank["reordered"] for r in results)
    assert results[0].rerank is not results[1].rerank


@pytest.mark.parametrize(
    "kwargs", [{"fuzzy": True}, {"source_type": "history"}, {"source_type": "friction"}]
)
def test_unsupported(search: Any, kwargs: dict) -> None:
    actual = run_search(search, **kwargs)
    assert actual.results == run_search(search, None, **kwargs).results
    assert actual.rerank["error"] == "unsupported_role" and not search.calls


async def test_semantic_role_commit_refusal_reports_no_hits(
    search: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_server.health.repository_readiness import (
        ReadinessClassifier,
        SemanticReadiness,
        SemanticReadinessState,
    )

    def dispatch(ctx, query, **kwargs):
        with ctx.sqlite_store._get_connection() as conn:
            conn.execute("UPDATE files SET size=COALESCE(size, 0)+1")
        return [{"file": "discarded.py", "semantic_source": "semantic"}]

    monkeypatch.setattr(
        ReadinessClassifier,
        "classify_semantic_registered",
        lambda *args: SemanticReadiness(SemanticReadinessState.READY),
    )
    monkeypatch.setattr(search.dispatcher, "search", dispatch)
    result = run_search(search, "calls", semantic=True)
    async with _connected(raw_stdio=True) as (wire, _):
        reply = await wire.result(
            "tools/call",
            {
                "name": "search_code",
                "arguments": {"query": QUERY, "role": "calls", "semantic": True},
            },
        )
    assert reply["isError"]
    payload = reply["structuredContent"]
    assert result.code == payload["code"] == "semantic_not_ready"
    assert not result.results and not payload["results"]
    for diag in (result.rerank, payload["rerank"]):
        assert diag["error"] == "unsupported_role"
        assert diag["returned_count"] == 0


def test_simple_and_semantic_skip(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_server.dispatcher import SimpleDispatcher

    request = RoleRequest()
    semantic = SimpleNamespace(search=lambda **kwargs: [{"file": "semantic.py", "score": 0.8}])
    monkeypatch.setattr(search.dispatcher, "_get_semantic_indexer", lambda ctx: semantic)
    actual_hits = list(
        search.dispatcher.search(
            search.ctx, QUERY, semantic=True, role="calls", role_request=request
        )
    )
    assert actual_hits == list(search.dispatcher.search(search.ctx, QUERY, semantic=True))
    assert actual_hits[0]["file"] == "semantic.py"
    assert request.diagnostics["error"] == "unsupported_role"
    search.dispatcher = SimpleDispatcher()
    actual = run_search(search)
    assert actual.results == run_search(search, None).results
    assert actual.rerank["error"] == "unsupported_role" and not search.calls


@pytest.mark.parametrize(
    "denial",
    [
        "unset",
        "unknown",
        "lexical_only",
        "standalone_local",
        "fleet_local",
        "no_opt_in",
        "egress",
        "learned",
        "provider",
        "bad_mode",
        "off",
    ],
)
def test_denied_before_setup(search: Any, monkeypatch: pytest.MonkeyPatch, denial: str) -> None:
    import os

    from mcp_server.config import settings
    from mcp_server.indexer.reranker import TFIDFReranker
    from mcp_server.indexing import decision_policy

    def fail(*args: Any, **kwargs: Any) -> None:
        pytest.fail("denied path reached a forbidden operation")

    lookup = os.environ.get

    def guarded(name: str, default: Any = None) -> Any:
        if name == "TYPESAFE_API_KEY":
            fail()
        return lookup(name, default)

    monkeypatch.setenv("MCP_ROLE_DECISIONS", "shadow")
    monkeypatch.setenv("TYPESAFE_API_KEY", "offline-only")
    monkeypatch.setattr(os.environ, "get", guarded)
    monkeypatch.setattr(decision_policy._JevRequest, "ask", fail)
    monkeypatch.setattr(TFIDFReranker, "initialize", fail)
    search.dispatcher._role_fixture = None
    if denial == "unset":
        monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE")
    elif denial == "no_opt_in":
        monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS")
    elif denial == "egress":
        monkeypatch.setattr(settings, "commercial_egress_allowed", lambda: False)
    elif denial == "learned":
        monkeypatch.setattr(settings, "learned_models_allowed", lambda: False)
    elif denial == "provider":
        monkeypatch.setenv("MCP_ROLE_DECISION_PROVIDER", "unknown")
    elif denial in {"off", "bad_mode"}:
        monkeypatch.setenv("MCP_ROLE_DECISIONS", denial)
    else:
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", denial)
    baseline = run_search(search, None).results
    result = run_search(search)
    assert result.results == baseline
    assert result.rerank["attempted_count"] == 0
    assert result.rerank["error"] == ("off" if denial in {"off", "bad_mode"} else "denied")
    if denial in {"lexical_only", "unknown", "learned"}:
        monkeypatch.setenv("MCP_ROLE_DECISIONS", "enforce")
        assert run_search(search).results == baseline


@pytest.mark.parametrize("backend", ["sdk", "fixture"])
@pytest.mark.parametrize("stop", ["profile", "opt_in", "egress", "learned", "provider", "cancel"])
def test_revocation_at_attempt_admission(
    search: Any, monkeypatch: pytest.MonkeyPatch, caplog: Any, backend: str, stop: str
) -> None:
    import baml_sdk
    from mcp_server.config import settings
    from mcp_server.indexing import decision_policy

    monkeypatch.setenv("MCP_ROLE_DECISIONS", "shadow")
    monkeypatch.setenv("TYPESAFE_API_KEY", "private-fixture-key")
    ready = False
    checks = 0
    sends = []

    async def construct(*args: Any, **kwargs: Any) -> object:
        nonlocal ready
        ready = True
        return object()

    async def send(*args: Any, **kwargs: Any) -> None:
        sends.append(1)

    if backend == "sdk":
        search.dispatcher._role_fixture = None
        monkeypatch.setattr(baml_sdk, "RoleDecisionClient", construct)
        monkeypatch.setattr(baml_sdk, "DecideRoleFour", send)
    else:
        run = decision_policy._JevRequest._run

        async def start(*args: Any, **kwargs: Any) -> Any:
            nonlocal ready
            ready = True
            return await run(*args, **kwargs)

        monkeypatch.setattr(decision_policy._JevRequest, "_run", start)

    def check() -> bool:
        nonlocal checks
        if not ready:
            return False
        checks += 1
        # The policy has checked once. Revoke in the adapter's final callback.
        if checks == 2:
            if stop == "opt_in":
                monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS")
            elif stop == "egress":
                monkeypatch.setattr(settings, "commercial_egress_allowed", lambda: False)
            elif stop == "learned":
                monkeypatch.setattr(settings, "learned_models_allowed", lambda: False)
            elif stop == "provider":
                monkeypatch.setenv("MCP_ROLE_DECISION_PROVIDER", "unknown")
            else:
                monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
            return stop == "cancel"
        return False

    baseline = run_search(search, None, limit=4)
    result = run_search(search, limit=4, request=RoleRequest(cancel_check=check))
    assert checks >= 2
    assert (len(sends), len(search.calls), result.rerank["attempted_count"]) == (0, 0, 0)
    assert result.results == baseline.results and not result.rerank["reordered"]
    assert result.rerank["error"] == ("cancelled" if stop == "cancel" else "denied")
    assert result.rerank["provider"] is None
    for private in ("private-fixture-key", QUERY, "lib.py", "relative_path"):
        assert private not in caplog.text and private not in str(result.rerank)


async def test_wire_revoke_egress_before_dispatch(
    search: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import baml_sdk
    from mcp_server.indexer.reranker import RoleDecisionReranker

    monkeypatch.setenv("MCP_ROLE_DECISIONS", "shadow")
    monkeypatch.setenv("TYPESAFE_API_KEY", "offline-only")
    search.dispatcher._role_fixture = None
    entered, release = threading.Event(), threading.Event()
    begin = RoleDecisionReranker._begin_attempt
    sends = []

    def barrier(ranker: RoleDecisionReranker) -> bool:
        entered.set()
        assert release.wait(2)
        return begin(ranker)

    async def construct(*args: Any, **kwargs: Any) -> object:
        return object()

    async def send(*args: Any, **kwargs: Any) -> None:
        sends.append(1)

    monkeypatch.setattr(RoleDecisionReranker, "_begin_attempt", barrier)
    monkeypatch.setattr(baml_sdk, "RoleDecisionClient", construct)
    monkeypatch.setattr(baml_sdk, "DecideRoleFour", send)
    baseline = await wire_search(limit=4)
    task = asyncio.create_task(wire_search(role="tests", limit=4))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "0")
    finally:
        release.set()
    payload = await task
    assert payload["results"] == baseline["results"]
    assert not sends and payload["rerank"]["attempted_count"] == 0
    assert payload["rerank"]["error"] == "denied"


def test_initialized_local_only_fallback(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_server.indexer.reranker import Result, TFIDFReranker

    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "standalone_local")
    texts = []

    async def initialize(local: TFIDFReranker, config: dict) -> Result:
        local.initialized = True

        def fit(documents: list[str]) -> Any:
            import numpy as np

            texts.extend(documents)
            return np.arange(len(documents))[:, None]

        local.vectorizer = SimpleNamespace(fit_transform=fit)
        local.cosine_similarity = lambda query, docs: [[float("assert" in d) for d in texts[1:]]]
        return Result.ok(None)

    monkeypatch.setattr(TFIDFReranker, "initialize", initialize)
    result = run_search(search, limit=4)
    assert Path(result.results[0].file).name == "test_lib.py"
    assert texts[0].startswith(QUERY) and "pytest" in texts[0]
    assert len(texts) == 5 and not search.calls
    assert result.rerank["provider"] == result.rerank["fallback_provider"] == "tfidf"
    assert result.rerank["outcome"] == "fallback_applied" and result.rerank["error"] == "denied"
    assert result.rerank["attempted_count"] == 0 and result.rerank["reordered"]


def test_uncalibrated_and_missing_dependency(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "sklearn.feature_extraction.text", None)
    search.dispatcher._role_fixture = None
    result = run_search(search)
    assert result.results == run_search(search, None).results
    assert result.rerank["error"] == "uncalibrated"
    assert result.rerank["fallback_error"] == "unavailable"
    assert result.rerank["provider"] is None and not result.rerank["attempted_count"]


def test_python_bootstrap_and_generation_swap(
    search: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_server import open_client
    from tests.fixtures.multi_repo import boot_test_server, build_temp_repo

    monkeypatch.setenv("RERANKER_TYPE", "role-decision")
    path, repo = build_temp_repo(
        tmp_path,
        "generation",
        seed_files={"lib.py": "def make_widget(): pass\n", "use.py": "make_widget()\n"},
    )
    with (
        boot_test_server(tmp_path, [path]) as server,
        open_client(workspace_root=path, registry_path=tmp_path / "registry.json") as client,
    ):
        fixture = search.dispatcher._role_fixture
        client.dispatcher._role_fixture = fixture
        options = ClientSearchOptions(query=QUERY, role="calls", limit=2)
        result = client.search_code(options)
        assert Path(result.results[0].file).name == "use.py"
        assert result.rerank["attempted_count"] == 2
        assert client.symbol_lookup(QUERY).defined_in.endswith("lib.py")

        async def swap(state: str) -> dict:
            answer = await fixture.predict(state)
            if len(search.calls) == 3:
                info = server.registry.get(repo)
                server.registry.update_indexed_commit(repo, info.last_indexed_commit, branch="main")
            return answer

        client.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, fixture.thresholds, swap)
        stale = client.search_code(options)
        assert stale.code == "index_unavailable" and stale.safe_fallback == "native_search"
        assert not stale.results and stale.rerank is None
        # The role model was asked, so the query is not repeated; it names the state.
        assert len(search.calls) == 4
        assert stale.readiness["state"] == "ready"


async def test_stdio_bootstrap(
    search: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from unittest.mock import MagicMock

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RERANKER_TYPE", "role-decision")
    monkeypatch.setenv("MCP_AUTO_INDEX", "false")
    monkeypatch.setattr(stdio_runner, "USE_SIMPLE_DISPATCHER", False)
    monkeypatch.setattr(stdio_runner, "_file_watcher", object())
    monkeypatch.setattr(stdio_runner, "_local_ctx", search.ctx)
    monkeypatch.setattr(stdio_runner, "plugin_manager", None)
    monkeypatch.setattr(stdio_runner, "PluginManager", MagicMock())
    monkeypatch.setattr(stdio_runner, "_log_grammar_availability", lambda: None)
    await stdio_runner.initialize_services()
    assert not stdio_runner.initialization_error
    dispatcher = stdio_runner.dispatcher
    assert dispatcher is not search.dispatcher
    dispatcher._role_fixture = search.dispatcher._role_fixture
    dispatcher._plugin_set_registry = search.dispatcher._plugin_set_registry
    try:
        search.dispatcher = dispatcher
        assert Path(run_search(search, "calls").results[0].file).name == "use.py"
    finally:
        dispatcher.shutdown()
        stdio_runner.sqlite_store.close()


def add_spans(search: Any, count: int) -> None:
    store = search.ctx.sqlite_store
    file_id = store.get_file_id_by_path("lib.py")
    for i in range(1, count):
        line = 3 + i * 3
        store.store_symbol(
            file_id, QUERY, "function", line, line + 1, signature=f"signature {line}"
        )


@pytest.mark.parametrize("limit,sizes", [(7, [4, 1, 1, 1]), (10, [4, 4])])
def test_spans_ties_tail_and_deadline(
    search: Any, monkeypatch: pytest.MonkeyPatch, limit: int, sizes: list[int]
) -> None:
    from mcp_server.indexer import reranker

    add_spans(search, 10)
    batches = []
    original = reranker.decide_role

    async def observe(**kwargs: Any) -> Any:
        batches.append(kwargs)
        return await original(**kwargs)

    async def predict(state: str) -> dict:
        # Two equal confident scores and a higher one. The others must not sort.
        probabilities = {6: 0.91, 9: 0.8, 12: 0.91, 21: 0.99}
        return {
            key: {"relevance": probabilities.get(slot["line_start"], 0.01)}
            for key, slot in json.loads(state)["slots"].items()
        }

    monkeypatch.setattr(reranker, "decide_role", observe)
    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, {1: 0.9, 4: 0.9}, predict)
    before = run_search(search, None, limit=limit)
    deadline = time.monotonic() + 1
    result = run_search(search, limit=limit, request=RoleRequest(deadline))
    assert [len(b["slots"]) for b in batches] == sizes
    assert result.rerank["attempted_count"] == len(sizes)
    assert len({b["deadline"] for b in batches}) == 1 and batches[0]["deadline"] <= deadline
    assert len({b["expected_mode"] for b in batches}) == 1
    slots = [slot for batch in batches for slot in batch["slots"]]
    assert [s.position for s in slots] == list(range(sum(sizes)))
    assert len({s.candidate_id for s in slots}) == len(slots)
    assert all(
        s.relative_path == "lib.py" and s.snippet == before.results[s.position].snippet
        for s in slots
    )
    order = [6, 1, 3] + [n for n in range(limit) if n not in {6, 1, 3}]
    assert result.results == tuple(before.results[i] for i in order)
    assert result.results[8:] == before.results[8:]


@pytest.mark.parametrize("case", ["malformed", "cancelled", "mode", "timeout", "provider_cancel"])
def test_discard_partial(search: Any, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "sklearn.feature_extraction.text", None)
    add_spans(search, 7)
    baseline = run_search(search, None, limit=7)
    stopped = threading.Event()
    attempts = []

    async def predict(state: str) -> dict:
        attempts.append(state)
        if len(attempts) == 2:
            if case == "malformed":
                return {}
            if case == "provider_cancel":
                raise asyncio.CancelledError
            if case == "mode":
                monkeypatch.setenv("MCP_ROLE_DECISIONS", "shadow")
            elif case == "cancelled":
                stopped.set()
            else:
                await asyncio.sleep(5)
        return {k: {"relevance": 1.0 if k == "slot_4" else 0.1} for k in json.loads(state)["slots"]}

    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, {1: 0.9, 4: 0.9}, predict)
    start = time.monotonic()
    result = run_search(search, limit=7, request=RoleRequest(start + 0.15, stopped.is_set))
    assert time.monotonic() - start < 0.5
    assert len(attempts) == result.rerank["attempted_count"] == 2
    assert result.results == baseline.results and not result.rerank["reordered"]
    assert result.rerank["error"] == {
        "malformed": "invalid_response",
        "mode": "denied",
        "provider_cancel": "cancelled",
    }.get(case, case)


@pytest.mark.parametrize("stop", ["timeout", "cancelled", "denied", "shadow"])
async def test_skip_optional_reads_without_budget_or_permission(
    search: Any, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    store = search.ctx.sqlite_store
    reads = []
    original = store.search_bm25

    def observe(*args: Any, **kwargs: Any) -> list:
        reads.append(kwargs["table"])
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "search_bm25", observe)
    if stop == "timeout":
        monkeypatch.setenv("MCP_RERANK_TIMEOUT_S", "0")
    elif stop == "denied":
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
    elif stop == "shadow":
        monkeypatch.setenv("MCP_ROLE_DECISIONS", "shadow")
        monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS")
    baseline = run_search(search, None)
    result = run_search(search, request=RoleRequest(cancel_check=lambda: stop == "cancelled"))
    assert result.results == baseline.results
    assert result.rerank["error"] == ("denied" if stop == "shadow" else stop)
    if stop != "cancelled":
        payload = await wire_search(role="calls", limit=4)
        assert payload["results"] == (await wire_search(limit=4))["results"]
        assert payload["rerank"]["attempted_count"] == 0
    assert not reads and not search.calls
    # Without symbols the BM25 reads are essential to the baseline.
    result = run_search(search, query="widget", request=RoleRequest(deadline=0))
    assert reads and result.results == run_search(search, None, query="widget").results


@pytest.mark.parametrize("stop", ["timeout", "cancelled", "wire_timeout"])
async def test_blocked_optional_read_cannot_resume_enrichment(
    search: Any, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    from mcp_server.indexer import reranker

    baseline = run_search(search, None)
    entered, release, cancel = threading.Event(), threading.Event(), threading.Event()
    reads = []
    workers = []

    def blocked(*args: Any, **kwargs: Any) -> list:
        reads.append(kwargs["table"])
        workers.append(threading.current_thread())
        entered.set()
        release.wait(2)
        return []

    monkeypatch.setattr(search.ctx.sqlite_store, "search_bm25", blocked)
    monkeypatch.setattr(reranker, "_deadline_workers", threading.BoundedSemaphore(1))
    monkeypatch.setenv("MCP_RERANK_TIMEOUT_S", "1" if stop == "cancelled" else "0.15")
    try:
        if stop == "wire_timeout":
            task = asyncio.create_task(wire_search(role="calls", limit=4))
        else:
            request = RoleRequest(cancel_check=cancel.is_set)
            task = asyncio.create_task(asyncio.to_thread(run_search, search, request=request))
        assert await asyncio.to_thread(entered.wait, 1)
        if stop == "cancelled":
            cancel.set()
            release.set()
        result = await asyncio.wait_for(task, timeout=0.7)
        if stop == "wire_timeout":
            assert result["results"] == (await wire_search(limit=4))["results"]
            diag = result["rerank"]
        else:
            assert result.results == baseline.results
            diag = result.rerank
        assert diag["error"] == stop.removeprefix("wire_")
        assert diag["attempted_count"] == 0 and not diag["reordered"]
        if stop == "timeout":
            assert not reranker._deadline_workers.acquire(blocking=False)
            payload = await wire_search(role="calls", limit=4)
            assert payload["results"] == (await wire_search(limit=4))["results"]
            assert payload["rerank"]["error"] == "timeout"
    finally:
        release.set()
    await asyncio.to_thread(workers[0].join, 1)
    assert not workers[0].is_alive()
    assert reads == ["fts_code"] and not search.calls
    assert reranker._deadline_workers.acquire(blocking=False)
    reranker._deadline_workers.release()


def test_zero_budget_and_prior_cancellation(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = run_search(search, None)
    result = run_search(search, request=RoleRequest(cancel_check=lambda: True))
    assert result.results == baseline.results and result.rerank["error"] == "cancelled"
    monkeypatch.setenv("MCP_RERANK_TIMEOUT_S", "0")
    result = run_search(search)
    assert result.results == baseline.results and result.rerank["error"] == "timeout"
    assert not search.calls


@pytest.mark.parametrize("running_loop", [False, True])
def test_late_cleanup(
    search: Any, monkeypatch: pytest.MonkeyPatch, caplog: Any, running_loop: bool
) -> None:
    add_spans(search, 7)
    baseline = run_search(search, None, limit=7)
    monkeypatch.setenv("MCP_RERANK_TIMEOUT_S", "0.08")
    loops = []
    finished = threading.Event()
    release = threading.Event()

    async def slow(state: str) -> dict:
        loops.append(asyncio.get_running_loop())
        try:
            await asyncio.sleep(4)
        except asyncio.CancelledError:
            # Withhold cleanup until the caller is demonstrably free.
            stop = time.monotonic() + 1.0
            while not release.is_set() and time.monotonic() < stop:
                try:
                    await asyncio.sleep(0.005)
                except asyncio.CancelledError:
                    continue
            finished.set()
            raise RuntimeError("private-late-error")
        raise AssertionError("expected cancellation")

    async def inside_loop() -> Any:
        return run_search(search, limit=7)

    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, {1: 0.9, 4: 0.9}, slow)
    started = time.monotonic()
    try:
        result = asyncio.run(inside_loop()) if running_loop else run_search(search, limit=7)
        elapsed = time.monotonic() - started
        assert elapsed < 0.35 and not finished.is_set()
        assert result.results == baseline.results and result.rerank["error"] == "timeout"
        assert result.rerank["attempted_count"] == 1
        snapshot = dict(result.rerank)
    finally:
        release.set()
    assert finished.wait(1.0)
    stop = time.monotonic() + 1.0
    while not loops[0].is_closed() and time.monotonic() < stop:
        time.sleep(0.005)
    assert len(loops) == 1 and loops[0].is_closed()
    from mcp_server.indexing import decision_policy

    assert not decision_policy._pending
    assert result.rerank == snapshot and not snapshot["reordered"]
    assert "private-late-error" not in caplog.text
    assert "never retrieved" not in caplog.text and "Task was destroyed" not in caplog.text
    print(
        f"running loop {running_loop}, returned {elapsed:.3f}s, closed {time.monotonic()-started:.3f}s"
    )


def test_bm25_membership_and_private_fields(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store = search.ctx.sqlite_store
    repo = store.get_repository(str(search.ctx.workspace_root))["id"]
    name = "htmlcov/noise.py"
    file_id = store.store_file(repo, search.ctx.workspace_root / name, name, language="python")
    decoy = "unrelated_private_source"
    body = "some earlier source words\n" * 60 + "make_widget()"
    store.store_chunk(file_id, decoy, 0, len(decoy), 1, 1, "decoy", "decoy", name)
    store.store_chunk(file_id, body, 0, len(body), 101, 161, "target", "target", name)
    store._refresh_fts_code_for_file(file_id)
    kwargs = {"query": "widget", "limit": 5, "include_source_metadata": True}
    baseline = run_search(search, None, **kwargs)
    monkeypatch.setattr(
        search.dispatcher,
        "_apply_reranker",
        lambda *args, **kwargs: pytest.fail("role results entered the generic reranker"),
    )
    reads = []
    lexical_read = store.search_bm25

    def read(query: str, *, table: str, limit: int) -> list:
        reads.append((query, table))
        return lexical_read(query, table=table, limit=limit)

    monkeypatch.setattr(store, "search_bm25", read)
    result = run_search(search, "config", **kwargs)
    assert reads == [('"widget"', "fts_code")]
    assert len(result.results) == len(baseline.results) == 5
    assert Path(result.results[0].file).name == "config.yaml"
    assert sorted(result.results, key=lambda h: h.file) == sorted(
        baseline.results, key=lambda h: h.file
    )
    hit = next(hit for hit in result.results if hit.file.endswith(name))
    assert (hit.line, hit.line_end) == (101, 161)
    assert 101 < hit._snippet_line <= 161
    assert hit.snippet.endswith("make_<mark>widget</mark>()")
    assert result.rerank["attempted_count"] == len(search.calls) == 2
    assert "unrelated_private_source" not in json.dumps(search.calls)
    assert str(search.ctx.workspace_root) not in json.dumps(search.calls)
    assert "widget" not in json.dumps(result.rerank)
    assert "candidate_id" not in json.dumps(search.calls)
    assert all(call["query"] == "widget" for call in search.calls)
    assert len(run_search(search, "config", query="def make_widget", limit=4).results) == 4
    assert search.calls[-1]["query"] == "def make_widget"


async def test_stdio_budget_and_cancellation(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_server.cli import tool_handlers
    from mcp_server.indexer import reranker

    add_spans(search, 7)
    started = threading.Event()
    finished = threading.Event()
    seen = []
    original = reranker.decide_role

    async def observe(**kwargs: Any) -> Any:
        seen.append(kwargs["deadline"])
        started.set()
        try:
            while not kwargs["cancel_check"]():
                await asyncio.sleep(0.005)
            return await original(**kwargs)
        finally:
            finished.set()

    monkeypatch.setenv("MCP_RERANK_TIMEOUT_S", "60")
    monkeypatch.setattr(reranker, "decide_role", observe)
    before = time.monotonic()
    task = asyncio.create_task(
        tool_handlers.handle_search_code(
            arguments={"query": QUERY, "role": "tests"},
            dispatcher=search.dispatcher,
            repo_resolver=search.repo_resolver,
        )
    )
    assert await asyncio.to_thread(started.wait, 2)
    assert before < seen[0] < before + 10
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(finished.wait, 1)
    assert len(seen) == 1 and not search.calls


def test_outer_deadline_fences_late_constructor(
    search: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import baml_sdk
    from mcp_server.indexing import decision_policy

    monkeypatch.setenv("MCP_ROLE_DECISIONS", "shadow")
    monkeypatch.setenv("TYPESAFE_API_KEY", "fixture-only")
    monkeypatch.setenv("MCP_RERANK_TIMEOUT_S", "0.08")
    search.dispatcher._role_fixture = None
    loops = []
    sends = []
    release = threading.Event()

    async def construct(*args: Any, **kwargs: Any) -> object:
        # Simulate a blocked bridge that does not yield to the policy's timer.
        loops.append(asyncio.get_running_loop())
        release.wait(1.0)
        return object()

    async def send(*args: Any, **kwargs: Any) -> None:
        sends.append(1)

    monkeypatch.setattr(baml_sdk, "RoleDecisionClient", construct)
    monkeypatch.setattr(baml_sdk, "DecideRoleFour", send)
    baseline = run_search(search, None)
    start = time.monotonic()
    try:
        result = run_search(search)
        assert time.monotonic() - start < 0.35
        assert result.rerank["attempted_count"] == 0
        assert result.rerank["error"] == "timeout" and result.results == baseline.results
    finally:
        release.set()
    stop = time.monotonic() + 1.0
    while not loops[0].is_closed() and time.monotonic() < stop:
        time.sleep(0.005)
    assert len(loops) == 1 and loops[0].is_closed()
    assert not sends and not decision_policy._pending


def test_no_local_scoring_after_expired_init(search: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_server.indexer.reranker import Result, TFIDFReranker

    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    monkeypatch.setenv("MCP_RERANK_TIMEOUT_S", "0.08")
    release = threading.Event()
    finished = threading.Event()
    scored = []

    async def initialize(local: TFIDFReranker, config: dict) -> Result:
        release.wait(1.0)
        local.initialized = True
        asyncio.get_running_loop().call_soon(finished.set)
        return Result.ok(None)

    async def score(*args: Any, **kwargs: Any) -> None:
        scored.append(1)

    monkeypatch.setattr(TFIDFReranker, "initialize", initialize)
    monkeypatch.setattr(TFIDFReranker, "rerank", score)
    baseline = run_search(search, None)
    start = time.monotonic()
    try:
        result = run_search(search)
        assert time.monotonic() - start < 0.35
        assert result.rerank["error"] == "timeout" and result.results == baseline.results
    finally:
        release.set()
    assert finished.wait(1.0)
    assert not scored and not search.calls


def test_cleanup_occupies_worker_slots_until_drained(
    search: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_server.indexing import decision_policy

    monkeypatch.setenv("MCP_RERANK_TIMEOUT_S", "0.08")
    release = threading.Event()
    loops = []
    original = search.dispatcher._role_fixture

    async def blocked(state: str) -> dict:
        loops.append(asyncio.get_running_loop())
        release.wait(1)
        return await original.predict(state)

    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, original.thresholds, blocked)
    baseline = run_search(search, None)
    try:
        results = [run_search(search) for _ in range(3)]
        assert [r.rerank["attempted_count"] for r in results] == [1, 1, 0]
        assert all(
            r.rerank["error"] == "timeout" and r.results == baseline.results for r in results
        )
        assert len(loops) == 2
    finally:
        release.set()
    stop = time.monotonic() + 1.0
    while not all(loop.is_closed() for loop in loops) and time.monotonic() < stop:
        time.sleep(0.005)
    assert all(loop.is_closed() for loop in loops)
    assert not decision_policy._pending
    assert len(search.calls) == 2
    search.dispatcher._role_fixture = original
    assert Path(run_search(search).results[0].file).name == "test_lib.py"


async def test_debug_diagnostics_redact_query_and_provider_failure(
    search: Any, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    import logging
    import sys

    async def fail(state: str) -> dict:
        raise RuntimeError("private-provider-error " + state)

    monkeypatch.setitem(sys.modules, "sklearn.feature_extraction.text", None)
    monkeypatch.setattr(stdio_runner.tool_handlers, "DEBUG_MODE", True)
    search.dispatcher._role_fixture = RoleFixture(ROLE_LAYOUT, {1: 0.9, 4: 0.9}, fail)
    with caplog.at_level(logging.INFO):
        reply = await stdio_runner.call_tool("search_code", {"query": QUERY, "role": "tests"})
    payload = reply.structured_content
    assert payload["rerank"]["error"] == "unavailable"
    assert payload["rerank"]["attempted_count"] == 1
    assert payload["rerank"]["failed_provider"] == "jev"
    assert payload["rerank"]["outcome"] == "failed"
    assert "private-provider-error" not in str(reply)
    for text in ("private-provider-error", QUERY, "lib.py", "relative_path"):
        assert text not in caplog.text
