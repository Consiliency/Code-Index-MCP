"""Read-only search adapters and deterministic hybrid selection."""

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mcp_server import gateway
from mcp_server.indexer.hybrid_search import HybridSearch, HybridSearchConfig, SearchResult
from mcp_server.storage.sqlite_store import SQLiteStore


@pytest.mark.asyncio
async def test_registered_backends_read_existing_tables_and_share_paths(tmp_path, monkeypatch):
    store = SQLiteStore(str(tmp_path / "db"))
    repo = store.create_repository(str(tmp_path), "demo")
    path = str(tmp_path / "lib.py")
    key = store.store_file(repo, path, "lib.py", language="python", content_hash="demo")
    store.store_symbol(key, "TargetName", "class", 4, 4)
    with store._get_connection() as conn:
        conn.execute(
            "INSERT INTO fts_code(content, file_id) VALUES (?,?)",
            ("\n\n\nclass TargetName: pass", key),
        )
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
    monkeypatch.setattr(gateway, "_repo_search_backends", {})
    ctx = SimpleNamespace(repo_id="demo", sqlite_store=store, workspace_root=tmp_path)
    bm25, fuzzy, hybrid = gateway._search_backends_for_repo(ctx)
    with store._get_connection() as conn:
        assert conn.execute("PRAGMA schema_version").fetchone()[0] == version
    assert bm25.search("TargetName")[0]["filepath"] == path
    assert bm25.search("TargetName", language="rust") == []
    typo = fuzzy.search("TargtName")[0]
    assert (typo["file"], typo["line"], typo["snippet"]) == (path, 4, "TargetName")
    fused = await hybrid.search("TargetName")
    assert [(hit["filepath"], hit["line"]) for hit in fused] == [(path, 4)]
    store.close()


def hit(path, score):
    return SearchResult(path, path, score, "sample", source="bm25")


@pytest.mark.asyncio
@pytest.mark.parametrize("limits", [(1, 10), (10, 1)])
@pytest.mark.parametrize(
    "paths",
    [["top.py", "other.py", "info.md"], ["top.py", "other.py"], ["top.md", "more.md", "other.md"]],
)
async def test_hybrid_cache_is_order_independent(limits, paths, monkeypatch):
    engine = HybridSearch(storage=None, config=HybridSearchConfig())
    branch = AsyncMock(return_value=[[hit(p, 1.0) for p in paths]])
    monkeypatch.setattr(engine, "_parallel_search", branch)
    for limit in (*limits, *limits):
        rows = await engine.search("sample", limit=limit)
        assert [row["filepath"] for row in rows] == paths[:limit]
    calls = branch.await_count
    engine.set_weights(bm25=0.9)
    await engine.search("sample", limit=limits[0])
    assert branch.await_count == calls + 1
    engine.enable_methods(fuzzy=False)
    await engine.search("sample", limit=limits[0])
    assert branch.await_count == calls + 2


def test_repeated_file_cannot_vote_twice_in_one_hybrid_channel():
    engine = HybridSearch(storage=None)
    first, second = hit("sample.py", 1.0), hit("other.py", 0.8)
    expected = engine._reciprocal_rank_fusion([[first, second]])
    assert engine._reciprocal_rank_fusion([[first, first, second]]) == expected


@pytest.mark.parametrize("parallel", [True, False])
@pytest.mark.parametrize("branch", ["bm25", "fuzzy"])
async def test_branch_failure_propagates_and_retries(parallel, branch, monkeypatch):
    engine = HybridSearch(
        storage=None,
        bm25_indexer=object(),
        fuzzy_indexer=object(),
        config=HybridSearchConfig(parallel_execution=parallel),
    )
    failed = AsyncMock(side_effect=[RuntimeError("reader failed"), [hit("fixed.py", 1)]])
    for name in ("bm25", "fuzzy"):
        other = AsyncMock(return_value=[hit("other.py", 1)])
        monkeypatch.setattr(engine, f"_search_{name}", failed if name == branch else other)
    with pytest.raises(RuntimeError, match="reader failed"):
        await engine.search("needle")
    assert not engine._result_cache
    assert {row["filepath"] for row in await engine.search("needle")} == {"fixed.py", "other.py"}


async def test_hybrid_keeps_strong_negative_fts_scores():
    bm25 = SimpleNamespace(search=lambda *a, **kw: [{"filepath": "rare.py", "score": -15.376}])
    engine = HybridSearch(storage=None, bm25_indexer=bm25)
    assert [row["filepath"] for row in await engine.search("rare")] == ["rare.py"]


async def test_missing_registered_fts_and_invalid_query_are_not_cached_misses(sqlite_store):
    from mcp_server.client_types import SearchRequestError
    from mcp_server.storage.search_readers import GenerationBM25, lexical_rows

    reader = GenerationBM25(sqlite_store)
    engine = HybridSearch(storage=sqlite_store, bm25_indexer=reader)
    with pytest.raises(SearchRequestError, match="searchable"):
        await engine.search("++")
    with sqlite_store._get_connection() as conn:
        conn.execute("DROP TABLE fts_code")
    with pytest.raises(sqlite3.OperationalError, match="fts_code"):
        reader.search("needle")
    with pytest.raises(sqlite3.OperationalError, match="fts_code"):
        await engine.search("needle")
    with pytest.raises(sqlite3.OperationalError, match="fts_code"):
        lexical_rows(sqlite_store, "needle", 1)
    assert not engine._result_cache


async def test_hybrid_timeout_never_populates_cache(monkeypatch):
    engine = HybridSearch(
        storage=None, bm25_indexer=object(), semantic_indexer=SimpleNamespace(is_available=True)
    )
    bm25 = AsyncMock(side_effect=[TimeoutError(), [hit("a.py", 1)], [hit("a.py", 1)]])
    semantic = AsyncMock(side_effect=[[hit("b.py", 1)], TimeoutError(), [hit("b.py", 1)]])
    monkeypatch.setattr(engine, "_search_bm25", bm25)
    monkeypatch.setattr(engine, "_search_semantic", semantic)
    with pytest.raises(TimeoutError):
        await engine.search("needle")
    assert not engine._result_cache
    assert [row["filepath"] for row in await engine.search("needle")] == ["a.py"]
    assert not engine._result_cache
    assert {row["filepath"] for row in await engine.search("needle")} == {"a.py", "b.py"}


def test_structured_lexical_hits_and_misses_ignore_stale_auxiliary(
    sqlite_store: SQLiteStore,
) -> None:
    from mcp_server.storage.search_readers import lexical_rows

    repo = sqlite_store.create_repository("/fixture", "repo")
    key = sqlite_store.store_file(repo, "/fixture/current.py", "current.py")
    with sqlite_store._get_connection() as conn:
        conn.execute("CREATE VIRTUAL TABLE bm25_content USING fts5(filepath, content)")
        conn.execute("INSERT INTO bm25_content VALUES ('obsolete.py', 'shared stale')")
        conn.execute("INSERT INTO fts_code(content, file_id) VALUES ('shared current', ?)", (key,))
    assert lexical_rows(sqlite_store, "stale", 5) == []
    (row,) = lexical_rows(sqlite_store, "shared", 5)
    assert row["filepath"].endswith("current.py")
    with sqlite_store._get_connection() as conn:
        conn.execute("DROP TABLE fts_code")
    with pytest.raises(sqlite3.OperationalError, match="fts_code"):
        lexical_rows(sqlite_store, "stale", 5)


def test_legacy_integer_bm25_without_chunk_table(tmp_path: Path) -> None:
    from mcp_server.dispatcher import SimpleDispatcher

    path = tmp_path / "simple.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE VIRTUAL TABLE bm25_content USING fts5(file_id UNINDEXED, filepath, content)"
        )
        conn.execute("INSERT INTO bm25_content VALUES (7, 'sample.py', 'header\nneedle')")
    with closing(SQLiteStore(str(path))) as store:
        (hit,) = SimpleDispatcher().search(SimpleNamespace(sqlite_store=store), "needle")
        assert hit["file"] == "sample.py"
        assert (hit["line"], hit["snippet"]) == (2, "<mark>needle</mark>")
        assert hit["symbol"] is None


def test_fts_snippet_uses_content_in_reversed_layout(sqlite_store: SQLiteStore) -> None:
    from mcp_server.storage.search_readers import GenerationBM25

    repo = sqlite_store.create_repository("/fixture", "repo")
    key = sqlite_store.store_file(repo, "/fixture/current.py", "current.py")
    with sqlite_store._get_connection() as conn:
        conn.execute("DROP TABLE fts_code")
        conn.execute("CREATE VIRTUAL TABLE fts_code USING fts5(file_id UNINDEXED, content)")
        conn.execute("INSERT INTO fts_code VALUES (?, 'header\nneedle')", (key,))
    (hit,) = GenerationBM25(sqlite_store).search("needle")
    assert (hit["line"], hit["snippet"]) == (2, "<mark>needle</mark>")
