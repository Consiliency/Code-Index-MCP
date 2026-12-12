"""Exercise the admin search route without starting services."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, Request

from mcp_server import gateway
from mcp_server.client_types import ClientSearchResult
from mcp_server.indexer.bm25_indexer import BM25Indexer
from mcp_server.storage.sqlite_store import SQLiteStore


@pytest.fixture
def route(monkeypatch, tmp_path):
    ctx = SimpleNamespace(repo_id="registered", generation_key="fixture", workspace_root=tmp_path)
    monkeypatch.setattr(gateway, "get_repo_ctx", lambda request: ctx)
    monkeypatch.setattr(gateway, "_require_current_generation", lambda ctx: None)
    monkeypatch.setattr(gateway, "dispatcher", Mock())
    monkeypatch.setattr(gateway, "_search_backends_for_repo", lambda ctx: (None, None, None))
    monkeypatch.setattr(gateway, "query_cache", None)
    request = Request({"type": "http", "query_string": b""})

    async def search(**kwargs):
        return await gateway.search(request, q="TargetName", limit=1, **kwargs)

    return ctx, search


@pytest.mark.asyncio
@pytest.mark.parametrize("primary", [True, False])
@pytest.mark.parametrize("mode", ["auto", "bm25"])
async def test_search_filters_before_limit_even_on_fallback(route, monkeypatch, mode, primary):
    ctx, search = route
    store = ctx.sqlite_store = SQLiteStore(str(ctx.workspace_root / "index.db"))
    repo = store.create_repository(str(ctx.workspace_root), "demo")
    bm25 = BM25Indexer(store)
    for path, language, occurrences in (
        ("src/a.js", "javascript", 10),
        ("other/b.py", "python", 5),
        ("src/c.py", "python", 1),
    ):
        full = str(ctx.workspace_root / path)
        key = store.store_file(repo, full, path, language=language, content_hash=path)
        body = "TargetName " * occurrences
        with store._get_connection() as conn:
            conn.execute("INSERT INTO fts_code(content, file_id) VALUES (?,?)", (body, key))
        if primary:
            bm25.add_document(full, body, {"language": language})
    monkeypatch.setattr(gateway, "_search_backends_for_repo", lambda ctx: (bm25, None, None))
    shortcut = Mock(return_value=[{"filepath": "other/b.py", "score": 0}])
    monkeypatch.setattr(bm25, "_search_symbol_definitions", shortcut)
    rows = await search(mode=mode, language="python", file_filter="/src/")
    assert [row["file"] for row in rows] == [str(ctx.workspace_root / "src/c.py")]
    assert await search(mode=mode, language="rust", file_filter="/src/") == []
    shortcut.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode, filters",
    [
        ("fuzzy", {"file_filter": "src"}),
        ("classic", {"language": "python"}),
        ("semantic", {"file_filter": "src"}),
        ("hybrid", {"language": "python"}),
        ("bm25", {"source_type": "history"}),
        ("fuzzy", {"include_source_metadata": True}),
        ("hybrid", {"source_type": "friction"}),
        ("auto", {"language": "python", "source_type": "history"}),
    ],
)
async def test_incompatible_scope_rejected_before_cache(route, mode, filters, monkeypatch):
    cache = SimpleNamespace(
        config=SimpleNamespace(enabled=True), get_cached_result=AsyncMock(return_value=[])
    )
    monkeypatch.setattr(gateway, "query_cache", cache)
    with pytest.raises(HTTPException) as err:
        await route[1](mode=mode, **filters)
    assert err.value.status_code == 400
    assert err.value.detail["code"] == "unsupported_search_filters"
    cache.get_cached_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_number_lines_exactly_once_across_cache_hits(route, monkeypatch):
    fuzzy = Mock()
    fuzzy.search_fuzzy.return_value = [{"file": "a.py", "line": 10, "snippet": "TargetName\nb"}]
    monkeypatch.setattr(gateway, "_search_backends_for_repo", lambda ctx: (None, fuzzy, None))
    cache = SimpleNamespace(
        config=SimpleNamespace(enabled=True),
        get_cached_result=AsyncMock(return_value=None),
        cache_result=AsyncMock(),
    )
    monkeypatch.setattr(gateway, "query_cache", cache)
    cold = await route[1](mode="fuzzy")
    cache.get_cached_result.return_value = cache.cache_result.await_args.args[1]
    assert cold == await route[1](mode="fuzzy")
    assert cold[0]["snippet"] == "10: TargetName\n11: b"
    fuzzy.search_fuzzy.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,status",
    [("search_failed", 500), ("unsupported_query", 400), ("unsupported_search_filters", 400)],
)
async def test_search_failure_is_not_a_ready_miss(route, code, status, monkeypatch):
    monkeypatch.setattr(
        gateway,
        "execute_search_service",
        lambda **kwargs: ClientSearchResult(query="TargetName", code=code),
    )
    with pytest.raises(HTTPException) as err:
        await route[1](mode="classic")
    assert err.value.status_code == status
    assert err.value.detail["code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["search", "symbol"])
@pytest.mark.parametrize("cached", [True, False])
async def test_gateway_does_not_return_stale_results_during_rebuild(tool, cached, monkeypatch):
    ctx = SimpleNamespace(repo_id="registered", generation_key=("a",), workspace_root="repo")
    resolver = Mock(spec=gateway.RepoResolver)
    resolver.is_current.return_value = True
    resolver.fresh_query_readiness.return_value = SimpleNamespace(ready=False, serving_stale=True)
    monkeypatch.setattr(gateway, "repo_resolver", resolver)
    monkeypatch.setattr(gateway, "get_repo_ctx", lambda req: ctx)
    monkeypatch.setattr(gateway, "dispatcher", Mock())
    monkeypatch.setattr(
        gateway, "execute_search_service", lambda **kw: ClientSearchResult(query="find")
    )
    cache = SimpleNamespace(
        config=SimpleNamespace(enabled=True),
        get_cached_result=AsyncMock(return_value=[] if cached else None),
        cache_result=AsyncMock(),
    )
    monkeypatch.setattr(gateway, "query_cache", cache)
    with pytest.raises(HTTPException) as failure:
        await getattr(gateway, tool)(Request({"type": "http", "query_string": b""}), "find")
    assert failure.value.status_code == 503
    assert failure.value.detail["safe_fallback"] == "native_search"
    resolver.fresh_query_readiness.assert_called_with(ctx)
    cache.cache_result.assert_not_awaited()
