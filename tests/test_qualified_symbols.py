"""Owner and query-plan regressions for the registered SQLite symbol paths."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import pytest

from mcp_server.cli.tool_handlers import handle_search_code, handle_symbol_lookup
from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher, IndexResultStatus
from mcp_server.dispatcher.query_intent import QueryIntent, classify
from mcp_server.health.repository_readiness import RepositoryReadiness, RepositoryReadinessState
from mcp_server.plugins.memory_aware_manager import MemoryAwarePluginManager
from mcp_server.plugins.plugin_set_registry import PluginSetRegistry
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
from mcp_server.storage.connection_pool import ConnectionPool
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.grammar_cache import cached_grammars


@contextmanager
def _generation(root: Path) -> Iterator[tuple[EnhancedDispatcher, RepoContext]]:
    store = SQLiteStore(str(root / "index.db"))
    ctx = RepoContext("repo", store, root, "main", SimpleNamespace(path=root, name="repo"))
    dispatcher = EnhancedDispatcher(
        plugins=[],
        enable_advanced_features=False,
        semantic_search_enabled=False,
        multi_repo_enabled=False,
        plugin_set_registry=PluginSetRegistry(MemoryAwarePluginManager(max_workers=1)),
    )
    try:
        yield dispatcher, ctx
    finally:
        dispatcher.shutdown()
        store.close()


@pytest.mark.parametrize("name", ["Wanted.reset", "包.重置", "A.B.reset", "NS::A::~A"])
def test_qualified_intent(name: str) -> None:
    assert classify(name) == (QueryIntent.SYMBOL, name, None)
    assert classify(f"def {name}") == (QueryIntent.SYMBOL, name, "function")
    assert classify("reset")[0] == QueryIntent.LEXICAL


async def test_python_sandbox_to_cold_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if "python" not in cached_grammars() and os.getenv("MCP_REQUIRE_GRAMMARS") != "1":
        pytest.skip("Local Python grammar is unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    source = tmp_path / "a.py"
    source.write_text(
        "class Other:\n    def reset(self): pass\n\n\n"
        "@decorator\nclass Wanted:\n    @classmethod\n    async def reset(cls): pass\n"
    )
    second = tmp_path / "z.py"
    second.write_text("class Wanted:\n    def reset(self): pass\n")
    with _generation(tmp_path) as (writer, ctx):
        for path in (second, source):
            result = writer.index_file(ctx, path, do_semantic=False)
            assert result.status == IndexResultStatus.INDEXED, result.error
        (worker,) = writer._plugin_set_registry.plugins_for(ctx.repo_id)
        assert isinstance(worker, SandboxedPlugin)
        assert writer.lookup(ctx, "Wanted.reset")["line"] == 8
        source.unlink()
        second.unlink()

    with _generation(tmp_path) as (reader, ctx):
        rows = ctx.sqlite_store.get_symbol("reset")
        assert len(rows) == 3
        assert sorted(json.loads(row["metadata"])["parent_class"] for row in rows) == [
            "Other",
            "Wanted",
            "Wanted",
        ]
        for name, line in [("Wanted.reset", 8), ("Other.reset", 2)]:
            definition = reader.lookup(ctx, name, limit=1)
            assert (definition["symbol"], definition["line"]) == (name, line)
            assert Path(definition["defined_in"]) == source
            for query in (name, f"def {name}"):
                (hit,) = reader.search(ctx, query, limit=1)
                assert (hit["symbol"], hit["line"], hit["file"]) == (name, line, str(source))
        for wrong in ("Missing.reset", "wanted.reset", "Wanted.Reset", "Wanted::reset"):
            assert reader.lookup(ctx, wrong) is None
        bare = reader.lookup(ctx, "reset")
        assert (bare["symbol"], bare["match_count"], bare["line"]) == ("Other.reset", 3, 2)
        assert [(hit["symbol"], hit["line"]) for hit in reader.search(ctx, "def reset")] == [
            ("Other.reset", 2),
            ("Wanted.reset", 8),
            ("Wanted.reset", 2),
        ]
        ready = RepositoryReadiness(RepositoryReadinessState.READY, repository_id=ctx.repo_id)
        resolver = SimpleNamespace(classify=lambda _: ready, resolve=lambda _: ctx)
        (search,) = await handle_search_code(
            arguments={"query": "Wanted.reset", "limit": 1},
            dispatcher=reader,
            repo_resolver=resolver,
        )
        (lookup,) = await handle_symbol_lookup(
            arguments={"symbol": "Wanted.reset"}, dispatcher=reader, repo_resolver=resolver
        )
        (hit,) = json.loads(search.text)
        definition = json.loads(lookup.text)
        assert hit["symbol"] == definition["symbol"] == "Wanted.reset"
        assert hit["line"] == definition["line"] == 8
        assert reader._plugin_set_registry.loaded_count(ctx.repo_id) == 0


def test_legacy_methods_and_source_aliases(tmp_path: Path) -> None:
    with _generation(tmp_path) as (_, ctx):
        store = ctx.sqlite_store
        repo = store.create_repository(str(tmp_path), "repo")
        src = store.store_file(repo, "src.py", "src.py", language="python")
        doc = store.store_file(repo, "guide.md", "guide.md", language="markdown")
        with store._get_connection() as conn:
            conn.execute("DROP INDEX idx_symbols_leaf")
        store.store_symbol(src, "run", "method", 1, 2)
        store.store_symbol(src, "run", "method", 3, 4, metadata={"parent_class": "Legacy"})
        store.store_symbol(src, "NS::Owner::do_it", "method", 5, 6)
        store.store_symbol(src, "Owner.重置", "method", 7, 8)
        store.store_symbol(doc, "do_it", "function", 1, 1)
        store.store_symbol(doc, "Legacy.run", "method", 2, 2)
    with _generation(tmp_path) as (reader, ctx):
        assert reader.lookup(ctx, "run")["line"] == 1
        assert reader.lookup(ctx, "Unknown.run") is None
        assert reader.lookup(ctx, "重置")["line"] == 7
        for query, line in [("Legacy.run", 3), ("do_it", 5), ("NS::Owner::do_it", 5)]:
            definition = reader.lookup(ctx, query)
            (hit,) = reader.search(ctx, query, limit=1)
            assert hit["line"] == definition["line"] == line
            assert hit["file"] == definition["defined_in"] == "src.py"


def test_readonly_generation_without_leaf_index(tmp_path: Path) -> None:
    with _generation(tmp_path) as (_, ctx):
        store = ctx.sqlite_store
        repo = store.create_repository(str(tmp_path), "repo")
        src = store.store_file(repo, "old.cpp", "old.cpp", language="cpp")
        store.store_symbol(src, "NS::run", "function", 7, 8)
        with store._get_connection() as conn:
            conn.execute("DROP INDEX idx_symbols_leaf")

    path = tmp_path / "index.db"
    pool = ConnectionPool(
        lambda: sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, check_same_thread=False),
        size=1,
    )
    with closing(SQLiteStore(str(path), pool=pool)) as reader:
        assert reader.get_symbol("NS::run")[0]["line_start"] == 7
        assert reader.get_symbol("run", include_aliases=True)[0]["line_start"] == 7


def test_legacy_bm25_only(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "index.db")) as conn, conn:
        conn.execute("CREATE VIRTUAL TABLE bm25_content USING fts5(filepath, content)")
        conn.execute("INSERT INTO bm25_content VALUES ('sample.py', 'Wanted.reset()')")
    with _generation(tmp_path) as (reader, ctx):
        assert reader.lookup(ctx, "Wanted.reset") is None
        (hit,) = reader.search(ctx, "Wanted.reset")
        assert hit["file"] == "sample.py"


def _probe_steps(reader: EnhancedDispatcher, ctx: RepoContext, name: str) -> int:
    """Measure VM instructions for the real symbol SELECT, excluding fallback and tracing."""
    sql = []
    with ctx.sqlite_store._get_connection() as conn:
        conn.set_trace_callback(sql.append)
        try:
            reader.lookup(ctx, name)
        finally:
            conn.set_trace_callback(None)
        (probe,) = [query for query in sql if "FROM symbols s" in query]
        plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + probe))
        assert "SCAN s" not in plan and "idx_symbols_name" in plan, plan
        assert ("idx_symbols_leaf" in plan) == ("." not in name and "::" not in name), plan
        steps = 0

        def count() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(count, 1)
        try:
            conn.execute(probe).fetchall()
        finally:
            conn.set_progress_handler(None, 0)
    return steps


def test_indexed_probes_ignore_unrelated_growth(tmp_path: Path) -> None:
    names = ["reset", "rare", "absent", "Wanted.reset", "Missing.reset", "NS::rare"]
    with _generation(tmp_path) as (_, ctx):
        store = ctx.sqlite_store
        repo = store.create_repository(str(tmp_path), "repo")
        src = store.store_file(repo, "src.py", "src.py", language="python")
        store.store_symbol(src, "reset", "method", 1, 1, metadata={"parent_class": "Wanted"})
        store.store_symbol(src, "NS::rare", "function", 2, 2)
        for i in range(12):
            store.store_symbol(src, f"Class{i}.reset", "method", 3 + i, 3 + i)

    with _generation(tmp_path) as (reader, ctx):
        before = {name: _probe_steps(reader, ctx, name) for name in names}
        with ctx.sqlite_store._get_connection() as conn:
            conn.executemany(
                "INSERT INTO symbols(file_id, name, kind, line_start, line_end) "
                "VALUES (?, ?, 'method', 1, 1)",
                ((src, f"{prefix}other{i}") for i in range(2048) for prefix in ("", "Owner.")),
            )
    with _generation(tmp_path) as (reader, ctx):
        after = {name: _probe_steps(reader, ctx, name) for name in names}
        for name in names:
            assert after[name] <= before[name] + 50, (name, before, after)
