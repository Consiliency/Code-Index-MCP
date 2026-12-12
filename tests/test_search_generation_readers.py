"""Read-only search adapters and deterministic hybrid selection."""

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
    ctx = SimpleNamespace(repo_id="demo", sqlite_store=store)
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
