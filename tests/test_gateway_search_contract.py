"""Exercise the admin search route without starting services."""

from pathlib import Path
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
    monkeypatch.setattr(gateway, "repo_resolver", None)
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
@pytest.mark.parametrize("details", ["Set PROFILE_KEY to a real key.", None])
async def test_failed_semantic_search_returns_the_reason_when_there_is_one(
    route, monkeypatch, details
):
    failed = ClientSearchResult(
        query="TargetName", code="semantic_search_failed", message="General.", details=details
    )
    monkeypatch.setattr(gateway, "execute_search_service", lambda **kwargs: failed)
    with pytest.raises(HTTPException) as err:
        await route[1](mode="semantic")
    assert err.value.status_code == 500
    assert err.value.detail["message"] == "General."
    assert err.value.detail.get("details") == details
    assert ("details" in err.value.detail) is (details is not None)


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


@pytest.mark.parametrize("mode", ["bm25", "hybrid", "classic"])
async def test_chunk_excerpt_line_numbers_keep_the_chunk_span(
    route, search_cache, sqlite_store, monkeypatch, mode
):
    ctx, search = route
    ctx.sqlite_store = sqlite_store
    repo = sqlite_store.create_repository(str(ctx.workspace_root), "demo")
    file_id = sqlite_store.store_file(repo, ctx.workspace_root / "example.py", "example.py")
    body = "".join(f"line{i:02} some words follow\n" for i in range(1, 76)) + "TargetName"
    sqlite_store.store_chunk(file_id, body, 0, len(body), 1, 76, "chunk", "node", "example")
    sqlite_store._refresh_fts_code_for_file(file_id, source=body)

    bm25 = gateway.GenerationBM25(sqlite_store)
    hybrid = gateway.HybridSearch(
        sqlite_store,
        bm25_indexer=bm25,
        config=gateway.HybridSearchConfig(enable_fuzzy=False, enable_semantic=False),
    )
    monkeypatch.setattr(gateway, "_search_backends_for_repo", lambda ctx: (bm25, None, hybrid))
    gateway.dispatcher.search.side_effect = lambda ctx, query, **kw: bm25.search(query)

    cold = await search(mode=mode)
    assert cold == await search(mode=mode)
    assert search_cache.set.await_count == 1
    (hit,) = cold
    assert set(hit) == {"file", "start_line", "end_line", "snippet"}
    assert (hit["start_line"], hit["end_line"]) == (1, 76)
    assert hit["snippet"].splitlines()[-1] == "76: <mark>TargetName</mark>"
    if mode == "hybrid":
        monkeypatch.setattr(gateway, "query_cache", None)
        assert cold == await search(mode=mode)
        assert hybrid._search_stats["cache_hits"] == 1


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


@pytest.fixture
def search_cache(monkeypatch):
    values = {}
    backend = SimpleNamespace(
        get=AsyncMock(side_effect=values.get),
        set=AsyncMock(side_effect=lambda key, value, *args: values.update({key: value})),
    )
    monkeypatch.setattr(gateway, "query_cache", gateway.QueryResultCache(backend))
    return backend


@pytest.mark.parametrize(
    "change", ["before_retry", "during_hit", "during_miss", "replace_hit", "replace_miss"]
)
async def test_http_semantic_rechecks_mapping(route, search_cache, monkeypatch, change):
    from mcp_server.health import repository_readiness
    from tests.test_repository_readiness import (
        _make_semantic_repo_info,
        _profile,
        _seed_semantic_rows,
    )

    ctx, search = route
    info, store = _make_semantic_repo_info(ctx.workspace_root)
    ctx.registry_entry, ctx.sqlite_store, ctx.workspace_root = info, store, info.path
    _seed_semantic_rows(info.index_path, with_summary=True, with_vector=True)
    (info.path / ".index_metadata.json").write_text(
        '{"semantic_profile":"oss_high","semantic_profiles":{"oss_high":'
        '{"compatibility_fingerprint":"fingerprint-1","model_dimension":4096,'
        '"collection_name":"code_index__oss_high__v1"}}}'
    )
    monkeypatch.setattr(repository_readiness, "_current_semantic_profile", _profile)
    monkeypatch.setattr(gateway, "repo_resolver", None)

    def remove_mapping():
        with store._get_connection() as conn:
            conn.execute("DELETE FROM semantic_points")

    def dispatch(*args, **kwargs):
        if change.startswith("replace"):
            with store._get_connection() as conn:
                assert conn.execute("UPDATE semantic_points SET point_id=2").rowcount == 1
        elif change != "before_retry":
            remove_mapping()
        if change.endswith("_miss"):
            return []
        return [{"file": "README.md", "semantic_source": "semantic"}]

    gateway.dispatcher.search.side_effect = dispatch
    try:
        if change == "before_retry":
            assert await search(mode="semantic")
            remove_mapping()
        with pytest.raises(HTTPException) as refusal:
            await search(mode="semantic")
        assert refusal.value.status_code == 503
        assert refusal.value.detail["code"] == "semantic_not_ready"
        if change.startswith("replace"):
            assert refusal.value.detail["semantic_readiness"]["state"] == "semantic_stale"
            gateway.dispatcher.search.side_effect = None
            gateway.dispatcher.search.return_value = [
                {"file": "README.md", "semantic_source": "semantic"}
            ]
            assert await search(mode="semantic")
        search_cache.get.assert_not_awaited()
        search_cache.set.assert_not_awaited()
    finally:
        store.close()


async def test_registered_relative_result_uses_selected_root_on_cold_and_cached_reads(
    route, search_cache, monkeypatch
):
    ctx, search = route
    cwd = ctx.workspace_root / "a"
    ctx.workspace_root = ctx.workspace_root / "b"
    cwd.mkdir()
    ctx.workspace_root.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(ctx.workspace_root))
    fuzzy = Mock()
    fuzzy.search_fuzzy.return_value = [{"file": "src/example.py", "line": 8, "snippet": "cat"}]
    monkeypatch.setattr(gateway, "_search_backends_for_repo", lambda ctx: (None, fuzzy, None))
    cold = await search(mode="fuzzy")
    assert cold[0]["file"] == str(ctx.workspace_root / "src/example.py")
    assert cold == await search(mode="fuzzy")
    fuzzy.search_fuzzy.assert_called_once()
    # An answer kept from other roots is not used.
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(cwd))
    assert await search(mode="fuzzy") == []


async def test_http_semantic_refuses_a_different_ready_profile(route, search_cache, monkeypatch):
    from mcp_server.health.repository_readiness import SemanticReadiness, SemanticReadinessState

    ctx, search = route
    ctx.sqlite_store, ctx.registry_entry = object(), object()
    monkeypatch.setattr(gateway, "repo_resolver", None)
    monkeypatch.setattr(
        gateway.ReadinessClassifier,
        "classify_semantic_registered",
        Mock(
            side_effect=[
                SemanticReadiness(SemanticReadinessState.READY, profile_id=profile)
                for profile in ("first", "second")
            ]
        ),
    )
    gateway.dispatcher.search.return_value = [
        {"file": "first.py", "semantic_source": "semantic", "semantic_profile_id": "first"}
    ]
    with pytest.raises(HTTPException) as refusal:
        await search(semantic=True)
    assert refusal.value.status_code == 503
    assert refusal.value.detail["code"] == "semantic_not_ready"
    search_cache.set.assert_not_awaited()


@pytest.fixture
def hybrid_paths(sqlite_store, monkeypatch, tmp_path):
    ctx = SimpleNamespace(
        repo_id="registered",
        generation_key="fixture",
        workspace_root=tmp_path,
        sqlite_store=sqlite_store,
    )
    monkeypatch.setattr(gateway, "get_repo_ctx", lambda request: ctx)
    monkeypatch.setattr(gateway, "repo_resolver", None)
    monkeypatch.setattr(gateway, "_repo_search_backends", {})
    monkeypatch.setattr(gateway, "hybrid_search", gateway.HybridSearch(sqlite_store))
    monkeypatch.setattr(
        gateway.GenerationFuzzy,
        "search",
        lambda *a, **kw: [{"file": "second.py", "score": 1}],
    )
    request = Request({"type": "http", "query_string": b""})

    async def paths(query="query"):
        rows = await gateway.search(request, q=query, mode="hybrid", limit=2)
        return [Path(row["file"]).name for row in rows]

    return paths


async def test_hybrid_admin_changes_reach_warm_engines_and_http_cache(
    hybrid_paths, search_cache, monkeypatch
):
    monkeypatch.setattr(
        gateway.GenerationBM25,
        "search",
        lambda *a, **kw: [{"filepath": "first.py", "score": -1}],
    )
    admin = SimpleNamespace(username="admin")
    assert await hybrid_paths() == await hybrid_paths() == ["first.py", "second.py"]
    assert search_cache.set.await_count == 1
    await gateway.update_search_weights(bm25=0.1, fuzzy=0.9, current_user=admin)
    assert await hybrid_paths() == ["second.py", "first.py"]
    await gateway.toggle_search_methods(fuzzy=False, current_user=admin)
    assert await hybrid_paths() == ["first.py"]


async def test_hybrid_http_retries_after_missing_fts_with_fuzzy_hit(
    hybrid_paths, sqlite_store, search_cache
):
    with sqlite_store._get_connection() as conn:
        conn.execute("DROP TABLE fts_code")
    for query, status, code in (("++", 400, "unsupported_query"), ("cat", 500, "search_failed")):
        with pytest.raises(HTTPException) as failure:
            await hybrid_paths(query)
        assert failure.value.status_code == status
        assert failure.value.detail["code"] == code
    search_cache.set.assert_not_awaited()
    with sqlite_store._get_connection() as conn:
        conn.execute("CREATE VIRTUAL TABLE fts_code USING fts5(content, file_id UNINDEXED)")
        conn.execute("INSERT INTO fts_code VALUES ('cat', 'match.py')")
    assert set(await hybrid_paths("cat")) == {"match.py", "second.py"}
