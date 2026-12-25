"""Offline search fidelity through real storage, dispatch, Python and in-process tools/call."""

import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import Mock

import jsonschema
import mcp.types as types
import pytest

from mcp_server import ClientSearchOptions, IndexItClient
from mcp_server.artifacts.semantic_profiles import SemanticProfileRegistry
from mcp_server.cli import stdio_runner
from mcp_server.client import search_result_for_gateway
from mcp_server.client_types import SearchRequestError
from mcp_server.config.env_vars import QdrantAuthConfigError
from mcp_server.config.settings import ModelEndpointRefused
from mcp_server.core.path_resolver import PathResolver
from mcp_server.dispatcher import EnhancedDispatcher, SimpleDispatcher
from mcp_server.dispatcher.dispatcher_enhanced import _semantic_borrower
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadiness,
    RepositoryReadinessState,
    SemanticReadiness,
    SemanticReadinessState,
)
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.semantic_indexer import SemanticIndexer
from tests.test_profile_aware_semantic_indexer import _patch_indexer_runtime, _sample_profiles
from tests.test_rerank_consumer_migration import ReversingTransport

LONG = "def paginate():\n    # " + "irrelevant " * 40 + "\n    return 0"
SHORT = "def mint():\n    return 'citrine'  # TODO"
PRIVATE = "private-source-id"


@pytest.fixture
def ctx(tmp_path: Path, sqlite_store: SQLiteStore) -> SimpleNamespace:
    sqlite_store.path_resolver = PathResolver(tmp_path)
    return SimpleNamespace(
        repo_id="orchard",
        workspace_root=tmp_path,
        registry_entry=SimpleNamespace(name="orchard", path=tmp_path),
        sqlite_store=sqlite_store,
        staging=False,
    )


@pytest.fixture
def dispatcher() -> Iterator[EnhancedDispatcher]:
    instance = EnhancedDispatcher(multi_repo_enabled=False, semantic_search_enabled=False)
    try:
        yield instance
    finally:
        instance.shutdown()


@pytest.fixture
def client(
    ctx: SimpleNamespace, dispatcher: EnhancedDispatcher, monkeypatch: pytest.MonkeyPatch
) -> IndexItClient:
    ready = RepositoryReadiness(RepositoryReadinessState.READY, repository_id=ctx.repo_id)
    resolver = SimpleNamespace(classify=lambda _: ready, resolve=lambda _: ctx)
    monkeypatch.setattr(
        ReadinessClassifier,
        "classify_semantic_registered",
        Mock(
            return_value=SemanticReadiness(
                SemanticReadinessState.READY,
                profile_id="oss-high",
                collection_name="semantic-oss-high",
            )
        ),
    )
    client = IndexItClient()
    client._dispatcher, client._repo_resolver = dispatcher, resolver
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    for key in (
        "_gate",
        "_lazy_summarizer",
        "sqlite_store",
        "initialization_error",
        "_indexing_thread",
    ):
        monkeypatch.setattr(stdio_runner, key, None)
    monkeypatch.setattr(stdio_runner, "_repo_resolver", resolver)
    monkeypatch.setattr(stdio_runner, "dispatcher", dispatcher)
    return client


async def _call(
    *, error: bool = False, name: str = "search_code", **arguments: Any
) -> dict[str, Any]:
    handler = stdio_runner._make_call_tool_handler(None)
    response = await handler(
        SimpleNamespace(session=None),
        types.CallToolRequestParams(name=name, arguments=arguments),
    )
    assert response.is_error is error, response
    payload = response.structured_content
    schema = next(t.output_schema for t in stdio_runner._build_tool_list() if t.name == name)
    jsonschema.validate(payload, schema)
    assert (
        sum(jsonschema.Draft202012Validator(branch).is_valid(payload) for branch in schema["oneOf"])
        == 1
    )
    return payload


@pytest.fixture
def inventory(ctx: SimpleNamespace, dispatcher: EnhancedDispatcher) -> Path:
    path = ctx.workspace_root / "inventory.py"
    content = LONG + "\n\n" + SHORT
    path.write_text(content)
    dispatcher._persist_index_shard(
        ctx,
        path,
        content,
        "python",
        {
            "symbols": [{"symbol": "mint", "kind": "function", "span": [5, 6]}],
            "chunks": [
                {"content": LONG, "line_start": 1, "line_end": 3, "chunk_id": "long"},
                {
                    "content": SHORT,
                    "line_start": 5,
                    "line_end": 6,
                    "chunk_id": PRIVATE,
                    "metadata": {"symbol": "mint", "kind": "function"},
                },
            ],
        },
    )
    return path


@pytest.mark.parametrize(
    "failure, logged",
    [
        (ModelEndpointRefused("Set PROFILE_KEY to a real key."), "Set PROFILE_KEY to a real key."),
        (RuntimeError("private detail"), "RuntimeError"),
    ],
)
def test_unavailable_semantic_index_logs_only_a_refusal_in_full(
    dispatcher: EnhancedDispatcher,
    ctx: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    logged: str,
) -> None:
    """After an upgrade, an index already in service must say which setting stopped it."""
    monkeypatch.setattr(dispatcher, "_semantic_enabled", True)
    registry = SimpleNamespace(lease=Mock(side_effect=failure))
    monkeypatch.setattr(dispatcher, "_semantic_registry", registry)
    with dispatcher._semantic_lease(ctx) as indexer:
        assert indexer is None
    assert f"Semantic generation unavailable ({logged})" in caplog.text
    assert "private detail" not in caplog.text


@pytest.mark.parametrize("refused", [True, False])
def test_failed_lease_keeps_only_our_own_refusal(
    dispatcher: EnhancedDispatcher,
    ctx: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    refused: bool,
) -> None:
    """Later errors chain what the lease keeps, so it must hold no other text and no frames."""

    def lease(*args: Any, **kwargs: Any) -> None:
        try:
            raise RuntimeError("private detail")
        except RuntimeError as exc:
            if not refused:
                raise
            refusal = ModelEndpointRefused("Set PROFILE_KEY to a real key.")
            raise RuntimeError(f"outer {exc}") from refusal

    monkeypatch.setattr(dispatcher, "_semantic_enabled", True)
    monkeypatch.setattr(dispatcher, "_semantic_registry", SimpleNamespace(lease=lease))
    with dispatcher._semantic_lease(ctx):
        kept = _semantic_borrower.get()[3]
    if refused:
        assert repr(kept) == "ModelEndpointRefused('Set PROFILE_KEY to a real key.')"
        assert kept.__traceback__ is kept.__context__ is kept.__cause__ is None
    else:
        assert kept is None


@pytest.mark.parametrize("stage", ["open", "query"])
@pytest.mark.parametrize(
    "failure, reason",
    [
        (ModelEndpointRefused("Set PROFILE_KEY to a real key."), "Set PROFILE_KEY to a real key."),
        (QdrantAuthConfigError("Set QDRANT_API_KEY."), "Set QDRANT_API_KEY."),
        (RuntimeError("private query at http://user:private@host"), None),
    ],
)
async def test_failed_semantic_search_explains_only_our_own_refusal(
    client: IndexItClient,
    inventory: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    reason: str | None,
    stage: str,
) -> None:
    fails = Mock(side_effect=failure)
    if stage == "open":
        monkeypatch.setattr(client.dispatcher, "_semantic_enabled", True)
        registry = SimpleNamespace(lease=fails)
        monkeypatch.setattr(client.dispatcher, "_semantic_registry", registry)
    else:
        indexer = SimpleNamespace(search=fails)
        monkeypatch.setattr(client.dispatcher, "_get_semantic_indexer", lambda _: indexer)

    reply = await _call(query="mint", semantic=True, error=True)
    result = client.search_code(ClientSearchOptions(query="mint", semantic=True))

    assert fails.call_count == 2
    assert reply["code"] == result.code == "semantic_search_failed"
    assert reply["message"] == result.message
    assert result.details == reply.get("details") == reason
    assert ("details" in reply) is (reason is not None)
    assert "private" not in json.dumps(reply) + str(result) + caplog.text
    searched = [r.getMessage() for r in caplog.records if "Search failed (" in r.getMessage()]
    assert len(searched) == 2 and all((reason or "SemanticSearchFailure") in m for m in searched)


@pytest.mark.parametrize(
    "extra", [{}, {"friction_categories": ["todo"]}, {"include_source_metadata": True}]
)
async def test_mixed_modes_are_refused_before_any_engine(
    client: IndexItClient,
    ctx: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
) -> None:
    lease = Mock(side_effect=AssertionError("unexpected semantic lease"))
    fuzzy = Mock(side_effect=AssertionError("unexpected fuzzy search"))
    monkeypatch.setattr(client.dispatcher, "_semantic_lease", lease)
    monkeypatch.setattr(ctx.sqlite_store, "search_files_fuzzy", fuzzy)
    args = dict(query="inventry.py", semantic=True, fuzzy=True, **extra)
    result = client.search_code(ClientSearchOptions(**args))
    assert result.code == "semantic_mode_conflict"
    assert not result.results and result.semantic_source is None
    assert result.semantic_fallback_status is None
    reply = await _call(**args, error=True)
    assert reply == {
        "code": result.code,
        "message": result.message,
        "error": "Conflicting search mode",
    }
    with pytest.raises(SearchRequestError, match="two separate searches"):
        list(client.dispatcher.search(ctx, **args))
    lease.assert_not_called()
    fuzzy.assert_not_called()
    ReadinessClassifier.classify_semantic_registered.assert_not_called()


@pytest.mark.parametrize("simple", [False, True])
async def test_cold_fts_terms_miss_and_failure(
    client: IndexItClient, ctx: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, simple: bool
) -> None:
    if simple:
        client._dispatcher = SimpleDispatcher()
        monkeypatch.setattr(stdio_runner, "dispatcher", client.dispatcher)
    store = ctx.sqlite_store
    file_id = store.store_file(
        store.create_repository(str(ctx.workspace_root), "repo"),
        str(ctx.workspace_root / "code.py"),
        "code.py",
    )
    with store._get_connection() as conn:
        conn.execute(
            "INSERT INTO fts_code(content, file_id) VALUES (?, ?)",
            ("# heading\n\ndef probe_token(): pass # foo.bar.baz C++ git-index", file_id),
        )
    for query in ("probe_token()", "foo.bar.baz", "C++", "git-index"):
        result = client.search_code(ClientSearchOptions(query=query))
        assert result.results[0].file.endswith("code.py")
        assert result.results[0].snippet
        assert result.results[0].line == 3
    assert (await _call(query="probe_token()"))["results"][0]["file"].endswith("code.py")
    miss = await _call(query="absent")
    assert miss["results"] == [] and miss["readiness"]["ready"]
    assert "code" not in miss
    assert (await _call(query="++", error=True))["code"] == "unsupported_query"

    def broken(*args: Any, **kwargs: Any) -> list:
        if kwargs.get("table") == "bm25_content":
            return []
        raise sqlite3.OperationalError("private storage failure")

    monkeypatch.setattr(store, "search_bm25", broken)
    result = client.search_code(ClientSearchOptions(query="absent"))
    assert result.code == "search_failed" and not result.results
    with pytest.raises(RuntimeError, match="search_failed"):
        search_result_for_gateway(result)
    failure = await _call(query="absent", error=True)
    assert failure["code"] == "search_failed" and "private" not in json.dumps(failure)


@pytest.mark.parametrize(
    "options",
    [
        {"semantic": True},
        {"fuzzy": True},
        {"source_type": "history"},
        {"include_source_metadata": True},
    ],
)
async def test_simple_refuses_unsupported_options(
    client: IndexItClient,
    ctx: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, Any],
) -> None:
    client._dispatcher = SimpleDispatcher()
    monkeypatch.setattr(stdio_runner, "dispatcher", client.dispatcher)
    search = Mock(side_effect=AssertionError("unexpected BM25"))
    monkeypatch.setattr(ctx.sqlite_store, "search_bm25", search)
    expected = (
        "unsupported_search_mode"
        if "semantic" in options or "fuzzy" in options
        else "unsupported_search_filters"
    )
    result = client.search_code(ClientSearchOptions(query="test", **options))
    assert result.code == expected and result.semantic_source is None
    assert (await _call(query="test", error=True, **options))["code"] == expected
    search.assert_not_called()


async def test_filter_and_fuzzy_failures_are_not_lexical_misses(
    client: IndexItClient, ctx: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = Mock(side_effect=sqlite3.OperationalError("private"))
    monkeypatch.setattr(ctx.sqlite_store, "search_chunks_by_source_metadata", failure)
    monkeypatch.setattr(ctx.sqlite_store, "search_symbols_fuzzy", failure)
    assert (await _call(query="x", fuzzy=True, source_type="friction", error=True))[
        "code"
    ] == "unsupported_search_filters"
    failure.assert_not_called()
    for options in ({"friction_categories": ["todo"]}, {"fuzzy": True}):
        assert (await _call(query="x", error=True, **options))["code"] == "search_failed"
    assert failure.call_count == 2


@pytest.fixture
def documents(dispatcher: EnhancedDispatcher) -> list[list[str]]:
    seen = []
    reverse = ReversingTransport()

    def record(request: dict) -> dict:
        seen.append([item["text"] for item in request["candidates"]])
        return reverse(request)

    dispatcher._reranker_type = "endpoint"
    dispatcher._reranker = dispatcher._build_reranker("endpoint", endpoint_rerank_transport=record)
    return seen


async def test_writer_point_reaches_lexical_and_semantic_rerank_and_clients(
    inventory: Path,
    documents: list[list[str]],
    client: IndexItClient,
    dispatcher: EnhancedDispatcher,
    ctx: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_indexer_runtime(monkeypatch, ctx.workspace_root)
    indexer = SemanticIndexer(
        staging=True,
        sqlite_store=ctx.sqlite_store,
        profile_registry=SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high"),
        semantic_profile="oss-high",
        qdrant_path=":memory:",
    )
    points = []
    monkeypatch.setattr(indexer, "_upsert_points_batched", lambda _, batch: points.extend(batch))
    prep = indexer._prepare_file_for_indexing(inventory)
    indexer._store_file_embeddings(inventory, prep, [[0.0] for _ in prep["embedding_inputs"]])
    point = next(item for item in points if item.payload.get("symbol") == "mint")
    selected = SimpleNamespace(payload=point.payload, id=point.id, score=0.85)
    indexer.qdrant.query_points = Mock(return_value=SimpleNamespace(points=[selected]))
    monkeypatch.setattr(dispatcher, "_get_semantic_indexer", lambda _: indexer)
    query = "citrine"
    read_chunk = Mock(wraps=ctx.sqlite_store.find_best_chunk_for_file)
    monkeypatch.setattr(ctx.sqlite_store, "find_best_chunk_for_file", read_chunk)
    for semantic in (False, True):
        read_chunk.reset_mock()
        args = dict(query=query, semantic=semantic, limit=1)
        match = client.search_code(ClientSearchOptions(**args)).results[0]
        assert read_chunk.call_count == (0 if semantic else 1)
        assert match.file.endswith(inventory.name)
        assert (match.line, match.line_end, match.symbol, match.language) == (
            5,
            6,
            "mint",
            "python",
        )
        assert documents[-1] == [SHORT]
        if semantic:
            assert match.snippet == SHORT
            assert match.semantic_source == "semantic"
            assert (
                search_result_for_gateway(client.search_code(ClientSearchOptions(**args)))[0][
                    "line_end"
                ]
                == 6
            )
        reply = await _call(**args)
        row = reply["results"][0]
        assert (row["line"], row["line_end"], row["symbol"]) == (5, 6, "mint")
        if semantic:
            assert row["snippet"] == SHORT and row["language"] == "python"
            assert row["semantic_profile_id"] == reply["semantic_profile_id"] == "oss-high"
        assert documents[-1] == [SHORT]
        if semantic:
            enriched = await _call(**args, include_source_metadata=True)
            assert enriched["results"][0]["source_metadata"]["records"][0]["category"] == "todo"
        for private in ("_rerank", PRIVATE, "embedding_text", "chunk_id"):
            assert private not in json.dumps(reply)


def test_filtered_split_point_keeps_selected_span_body_and_metadata(
    inventory: Path,
    dispatcher: EnhancedDispatcher,
    ctx: SimpleNamespace,
    documents: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = "    return 'citrine'  # TODO"
    search = Mock(
        return_value=[
            {
                "source_chunk_id": PRIVATE,
                "chunk_id": "derived",
                "span": [6, 6],
                "content": body,
                "symbol": "mint",
                "language": "python",
                "score": 0.9,
                "embedding_text": "private",
            }
        ]
    )
    monkeypatch.setattr(
        dispatcher, "_get_semantic_indexer", lambda _: SimpleNamespace(search=search)
    )
    rows = list(
        dispatcher.search(ctx, "concept", semantic=True, friction_categories=["todo"], limit=1)
    )
    assert search.call_args.kwargs["source_chunk_ids"] == [PRIVATE]
    assert rows[0]["source_metadata"]["records"][0]["category"] == "todo"
    assert (rows[0]["line"], rows[0]["line_end"], rows[0]["snippet"]) == (6, 6, body)
    assert documents == [[body]]
    assert not any(key in json.dumps(rows) for key in ("private", "chunk_id", "_rerank", "derived"))


@pytest.mark.parametrize("semantic", [False, True])
def test_rerank_can_promote_second_file_and_failure_retains_order(
    dispatcher: EnhancedDispatcher,
    ctx: SimpleNamespace,
    documents: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    semantic: bool,
) -> None:
    search = Mock(
        return_value=[
            {"file": "a.py", "code": "a", "metadata": {"language": "python"}, "score": 0.9},
            {"file": "b.py", "content": "b", "score": 0.8},
        ]
    )
    monkeypatch.setattr(
        dispatcher, "_get_semantic_indexer", lambda _: SimpleNamespace(search=search)
    )
    monkeypatch.setattr(
        ctx.sqlite_store,
        "search_bm25",
        Mock(
            return_value=[
                {"filepath": "a.py", "snippet": "a", "score": -0.9},
                {"filepath": "b.py", "snippet": "b", "score": -0.8},
            ]
        ),
    )
    args = dict(query="needle", limit=1, semantic=semantic)
    rows = list(dispatcher.search(ctx, **args))
    assert documents == [["a", "b"]]
    assert [row["file"] for row in rows] == ["b.py"]
    assert "_rerank" not in json.dumps(rows)
    if semantic:
        assert 1 < search.call_args.kwargs["limit"] <= 51
    monkeypatch.setattr(dispatcher._reranker, "rerank", Mock(side_effect=RuntimeError("offline")))
    fallback = list(dispatcher.search(ctx, **args))
    assert [row["file"] for row in fallback] == ["a.py"]
    if semantic:
        assert fallback[0]["snippet"] == "a" and fallback[0]["language"] == "python"


def test_summary_and_long_body_never_substitute_unrelated_source(
    inventory: Path,
    dispatcher: EnhancedDispatcher,
    ctx: SimpleNamespace,
    documents: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = "\n".join(f"line {i}" for i in range(8))
    search = Mock(
        return_value=[
            {
                "file": inventory.name,
                "kind": "file_summary",
                "content": "",
                "embedding_text": "private summary",
            },
            {"file": "other.py", "content": body, "span": [4, 11]},
        ]
    )
    monkeypatch.setattr(
        dispatcher, "_get_semantic_indexer", lambda _: SimpleNamespace(search=search)
    )
    code, summary = dispatcher.search(ctx, "concept", semantic=True)
    assert summary["snippet"] == ""
    assert code["line_end"] == 11 and code["snippet"] == "\n".join(body.splitlines()[:5])
    assert documents == [[inventory.name, body]]


async def test_symbol_storage_failure_does_not_claim_missing(
    client: IndexItClient, ctx: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ctx.sqlite_store, "_get_connection", Mock(side_effect=sqlite3.OperationalError("private"))
    )
    with pytest.raises(sqlite3.OperationalError):
        client.symbol_lookup("mint")
    reply = await _call(name="symbol_lookup", symbol="mint", error=True)
    assert "private" not in json.dumps(reply) and "result" not in reply
    assert (await _call(query="def mint", error=True))["code"] == "search_failed"


async def test_fuzzy_only_and_unavailable_semantic_owner(
    client: IndexItClient, inventory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_indexer = Mock(return_value=None)
    monkeypatch.setattr(client.dispatcher, "_get_semantic_indexer", get_indexer)
    fuzzy = await _call(query="inventry.py", fuzzy=True)
    assert fuzzy["results"][0]["file"].endswith(inventory.name)
    assert "semantic_source" not in fuzzy
    get_indexer.assert_not_called()
    failed = await _call(query="inventry.py", semantic=True, error=True)
    assert failed["code"] == "semantic_search_failed"
    assert failed["semantic_fallback_status"] == "failed_runtime"


async def test_escaped_vector_and_false_provenance_are_refused(
    client: IndexItClient, inventory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    point = {"source_chunk_id": PRIVATE, "relative_path": "other.py", "content": "private"}
    search = Mock(return_value=[point])
    monkeypatch.setattr(
        client.dispatcher, "_get_semantic_indexer", lambda _: SimpleNamespace(search=search)
    )
    failed = await _call(query="mint", semantic=True, friction_categories=["todo"], error=True)
    assert failed["code"] == "semantic_search_failed" and "private" not in json.dumps(failed)
    monkeypatch.setattr(client.dispatcher, "search", Mock(return_value=[{"file": "lexical.py"}]))
    assert (await _call(query="mint", semantic=True, error=True))[
        "code"
    ] == "semantic_search_failed"


def test_search_schema_preserves_frozen_tools_branches() -> None:
    """New refusals must not shift the branch numbers in the sealed parity matrix."""
    from scripts.protocol_receipts import (
        projection_digest,
        tools_schema_branch,
        verify_tools_nested_failure,
    )
    from tests.mcp_tool_effect_evidence import tool_frame

    schema = next(
        t.output_schema for t in stdio_runner._build_tool_list() if t.name == "search_code"
    )
    timeout = {"error": "Search timeout", "details": "Timed out"}
    failure = {
        "error": "Tool execution failed: search_code",
        "tool": "search_code",
        "details": "Failed",
    }
    assert tools_schema_branch(schema, timeout) == 5
    assert tools_schema_branch(schema, {"results": []}) == 6
    assert tools_schema_branch(schema, failure) == 8
    frame = {
        "jsonrpc": "2.0",
        "id": 3,
        "result": {
            "isError": True,
            "structuredContent": timeout,
            "content": [{"type": "text", "text": json.dumps(timeout)}],
        },
    }
    case = tool_frame("source", 3, frame, schema)
    for era in ("2025-11-25", "2026-07-28"):
        evidence = {
            "schema": "mcp_protocol_tools_nested_failure.v1",
            "protocol": era,
            "fixture": "sdk_stdio_search_timeout",
            "evidence_kind": "injected_handler",
            "output_schema": schema,
            "case": case,
            "entry_counts": {"service": 1, "settled": 1},
        }
        evidence["projection_sha256"] = projection_digest(evidence)
        assert verify_tools_nested_failure(evidence, era, "search-timeout") == {
            "tools.search_code.sync.search_timeout": case
        }


@pytest.mark.parametrize(
    ("query", "first", "target"),
    [
        ("cat", "concatenate", "cat"),
        ("cat", "concatenate", "cat_name"),
        ("cafe", "cafeteria", "café"),
        ("foo.bar", "foo", "foo.bar"),
        ("C++", "C", "C++"),
    ],
)
def test_fts_selected_chunk_owns_excerpt_span_metadata_and_rerank(
    ctx: SimpleNamespace,
    dispatcher: EnhancedDispatcher,
    documents: list[list[str]],
    query: str,
    first: str,
    target: str,
) -> None:
    path = ctx.workspace_root / "tokens.py"
    decoy = f"def unrelated(): return '{first}'  # TODO"
    body = f"def target(): return '{target}'  # FIXME"
    content = decoy + "\n" * 7 + body
    path.write_text(content)
    dispatcher._persist_index_shard(
        ctx,
        path,
        content,
        "python",
        {
            "symbols": [{"symbol": "target", "kind": "function", "span": [8, 8]}],
            "chunks": [
                {"content": decoy, "line_start": 1, "line_end": 1, "chunk_id": "decoy"},
                {
                    "content": body,
                    "line_start": 8,
                    "line_end": 8,
                    "chunk_id": "selected",
                    "metadata": {"symbol": "target", "kind": "function"},
                },
            ],
        },
    )
    (row,) = dispatcher.search(ctx, query, include_source_metadata=True)
    assert (row["line"], row["line_end"], row["symbol"]) == (8, 8, "target")
    assert row["source_metadata"]["records"][0]["category"] == "fixme"
    assert row["snippet"].replace("<mark>", "").replace("</mark>", "") == body
    assert documents == [[body]]


async def test_stdio_read_hint_uses_the_selected_checkout(
    inventory: Path,
    client: IndexItClient,
    dispatcher: EnhancedDispatcher,
    ctx: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd = ctx.workspace_root / "other"
    cwd.mkdir()
    (cwd / inventory.name).write_text("def different(): pass")
    monkeypatch.chdir(cwd)
    ready = RepositoryReadiness(
        RepositoryReadinessState.READY,
        repository_id=ctx.repo_id,
        registered_path=str(ctx.workspace_root),
    )
    monkeypatch.setattr(client._repo_resolver, "classify", lambda _: ready)
    point = {
        "relative_path": inventory.name,
        "file": str(inventory),
        "span": [5, 6],
        "symbol": "mint",
        "content": SHORT,
        "score": 0.85,
        "semantic_profile_id": "oss-high",
        "semantic_collection_name": "semantic-oss-high",
    }
    monkeypatch.setattr(
        dispatcher,
        "_get_semantic_indexer",
        lambda _: SimpleNamespace(search=Mock(return_value=[point])),
    )
    reply = await _call(query="citrine", semantic=True, repository="orchard")
    row = reply["results"][0]
    assert row["file"] == str(inventory)
    assert f"file_path='{inventory}'" in row["_usage_hint"]


async def test_lexical_history_hit_keeps_its_own_records_at_shared_line(
    client: IndexItClient, ctx: SimpleNamespace, documents: list[list[str]]
) -> None:
    from tests.test_history_issue_storage import _history_record

    store = ctx.sqlite_store
    repo = store.create_repository(str(ctx.workspace_root), "repo")
    issue, reflection = (
        _history_record(17, kind, "2026-07-05T00:00:00Z") for kind in ("issue", "reflection")
    )
    reflection["summary"] = "azurite"
    store.upsert_history_issue_documents(repo, [issue, reflection])
    (expected,) = store.search_chunks_by_source_metadata(source_type="history", query="azurite")

    reply = await _call(query="azurite", include_source_metadata=True)
    (hit,) = reply["results"]
    assert hit["line"] == 1 and "azurite" in hit["snippet"]
    assert hit["source_metadata"]["records"] == [reflection]
    assert documents == [[expected["snippet"]]]
    for private in ("chunk_id", "_rerank", "history:owner/repo", "history_dedupe_key"):
        assert private not in json.dumps(reply)
    (plain,) = client.dispatcher.search(ctx, "azurite")
    assert "source_metadata" not in plain


async def test_lexical_source_without_chunk_never_borrows_retained_note(
    client: IndexItClient, ctx: SimpleNamespace, documents: list[list[str]]
) -> None:
    from mcp_server.storage.search_readers import GenerationBM25

    store = ctx.sqlite_store
    repo = store.create_repository(str(ctx.workspace_root), "repo")
    key = store.store_file(repo, str(ctx.workspace_root / "shared.py"), "shared.py")
    source = "# introduction\n\nred blue"
    note = "# TODO red"
    store.store_chunk(
        key, note, 0, len(note), 41, 41, "private:note", "note", "shared", chunk_type="document"
    )
    store._refresh_fts_code_for_file(key, source=source)
    (hit,) = (await _call(query="red blue", include_source_metadata=True))["results"]
    (simple,) = SimpleDispatcher().search(ctx, "red blue")
    (generation,) = GenerationBM25(store).search("red blue")
    for row in (hit, simple, generation):
        assert row["line"] == 3 and "blue" in row["snippet"]
        assert row["symbol"] is None and "source_metadata" not in row
        assert "TODO" not in json.dumps(row) and "_rerank" not in json.dumps(row)
    assert documents == [[source]]


@pytest.mark.parametrize("identical", [False, True])
async def test_lexical_shared_path_keeps_both_bodies_and_qualified_symbol(
    identical: bool, client: IndexItClient, ctx: SimpleNamespace, documents: list[list[str]]
) -> None:
    store = ctx.sqlite_store
    repo = store.create_repository(str(ctx.workspace_root), "repo")
    key = store.store_file(
        repo, str(ctx.workspace_root / "shared.py"), "shared.py", language="python"
    )
    source = "def paint(self): return 'red ochre'  # FIXME"
    note = source if identical else "# TODO red"
    store.store_chunk(
        key, note, 0, len(note), 41, 41, "private:note", "note", "shared", chunk_type="document"
    )
    method = store.store_symbol(key, "paint", "method", 1, 1, metadata={"parent_class": "Palette"})
    store.store_chunk(
        key, source, 0, len(source), 1, 1, "private:source", "src", "shared", symbol_id=method
    )
    store._refresh_fts_code_for_file(key, source=source)
    reply = await _call(query="red", include_source_metadata=True)
    assert sorted(documents[0]) == sorted([note, source])
    hits = {row["symbol"]: row for row in reply["results"]}
    assert set(hits) == {None, "Palette.paint"}
    assert (hits[None]["line"], hits["Palette.paint"]["line"]) == (41, 1)
    if identical:
        with store._get_connection() as conn:
            conn.execute(
                "UPDATE files SET content_hash=? WHERE id=?",
                (hashlib.sha256(source.encode()).hexdigest(), key),
            )
        store.rebuild_generation_indexes()
        reread = await _call(query="red", include_source_metadata=True)
        assert sorted(hit["line"] for hit in reread["results"]) == [1, 41]
    for name, category, body in (
        (None, "fixme" if identical else "todo", note),
        ("Palette.paint", "fixme", source),
    ):
        hit = hits[name]
        assert hit["source_metadata"]["records"][0]["category"] == category
        assert hit["snippet"].replace("<mark>", "").replace("</mark>", "") == body
    (symbol,) = (await _call(query="Palette.paint", include_source_metadata=True))["results"]
    assert symbol["symbol"] == "Palette.paint"
    assert symbol["source_metadata"]["records"][0]["category"] == "fixme"
    assert "private:" not in json.dumps(reply)


@pytest.mark.parametrize("linked", [False, True])
def test_lexical_symbol_without_unique_chunk_omits_metadata(
    dispatcher: EnhancedDispatcher, ctx: SimpleNamespace, linked: bool
) -> None:
    store = ctx.sqlite_store
    repo = store.create_repository(str(ctx.workspace_root), "repo")
    key = store.store_file(repo, str(ctx.workspace_root / "overlap.py"), "overlap.py")
    symbol = store.store_symbol(key, "Canvas.paint", "method", 1, 2)
    for index, body in enumerate(("# TODO", "# FIXME")):
        store.store_chunk(
            key,
            body,
            0,
            len(body),
            1,
            1,
            str(index),
            str(index),
            "shared",
            symbol_id=symbol if linked else None,
        )
    (hit,) = dispatcher.search(ctx, "Canvas.paint", include_source_metadata=True)
    assert hit["symbol"] == "Canvas.paint"
    assert "source_metadata" not in hit
