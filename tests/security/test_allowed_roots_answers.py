"""MCP_ALLOWED_ROOTS with a real index and dispatcher: what is found, counted and left unsaid."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient, models

from mcp_server import gateway
from mcp_server.cli.tool_handlers import handle_search_code, handle_symbol_lookup
from mcp_server.client import IndexItClient
from mcp_server.client_types import ClientSearchOptions
from mcp_server.core.path_resolver import PathResolver
from mcp_server.dispatcher import EnhancedDispatcher
from mcp_server.dispatcher.simple_dispatcher import SimpleDispatcher
from mcp_server.health.repository_readiness import RepositoryReadiness, RepositoryReadinessState
from mcp_server.indexer.bm25_indexer import BM25Indexer
from mcp_server.indexer.hybrid_search import HybridSearch, HybridSearchConfig
from mcp_server.indexing.source_metadata import SEARCH_SOURCE_METADATA_VERSION
from mcp_server.security import AuthManager, SecurityConfig, UserRole
from mcp_server.security.path_allowlist import MAX_CANDIDATES, shown_hits
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils import semantic_indexer
from mcp_server.utils.mcp_client_wrapper import MCPClientWrapper

HIDDEN = 60  # More than any search reads ahead for a limit of 2.
OPEN = ("open/y.py", "open/z.py")


def _persist(dispatcher, ctx, name: str, body: str, symbols: list[str]) -> None:
    path = ctx.workspace_root / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(body, encoding="utf-8")
    marker = {
        "source_type": "friction",
        "category": "todo",
        "line": 1,
        "description": "later",
        "pattern": "TODO",
    }
    note = {
        "source_metadata": {"schema_version": SEARCH_SOURCE_METADATA_VERSION, "records": [marker]}
    }
    dispatcher._persist_index_shard(
        ctx,
        path,
        body,
        "python",
        {
            "symbols": [{"symbol": s, "kind": "function", "span": [1, 2]} for s in symbols],
            "chunks": [
                {
                    "content": body,
                    "line_start": 1,
                    "line_end": 2,
                    "chunk_id": name,
                    "metadata": note,
                }
            ],
        },
    )


def _build(base, files):
    """An index of ``files``: name, content and symbols of each."""
    root = base / "repo"
    root.mkdir(parents=True)
    store = SQLiteStore(str(base / "index.db"), PathResolver(root))
    ctx = SimpleNamespace(
        repo_id="orchard",
        generation_key="g",
        workspace_root=root,
        registry_entry=SimpleNamespace(name="orchard", path=root),
        sqlite_store=store,
        staging=False,
    )
    dispatcher = EnhancedDispatcher(multi_repo_enabled=False, semantic_search_enabled=False)
    for name, body, symbols in files:
        _persist(dispatcher, ctx, name, body, symbols)
    return ctx, dispatcher


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Many files outside the roots rank above the two inside. No test changes this index."""
    closed = "def shared():\n    return 'needle needle needle'\n"
    opened = "def shared():\n    return 'needle and several other plain words'\n"
    ctx, dispatcher = _build(
        tmp_path_factory.mktemp("roots"),
        [(f"closed/a{number:02}.py", closed, ["shared"]) for number in range(HIDDEN)]
        + [("closed/secret.py", "secretword = 1\n", ["secretword"])]
        + [(name, opened, ["shared"]) for name in OPEN],
    )
    yield ctx, dispatcher
    dispatcher.shutdown()


def _serve(monkeypatch, ctx, dispatcher):
    """Put one index behind the HTTP routes and the STDIO tools."""
    root, store = ctx.workspace_root, ctx.sqlite_store
    monkeypatch.delenv("MCP_ALLOWED_ROOTS", raising=False)
    monkeypatch.setenv("MCP_WORKSPACE_ROOT", str(root.parent))
    ready = RepositoryReadiness(
        RepositoryReadinessState.READY, repository_id="orchard", registered_path=str(root)
    )
    config = SecurityConfig(jwt_secret_key="k" * 32, rate_limit_requests=10_000)
    auth = AuthManager(config)
    for name, value in {
        "auth_manager": auth,
        "security_config": config,
        "get_repo_ctx": lambda request: ctx,
        "_require_current_generation": lambda ctx: None,
        "repo_resolver": None,
        "query_cache": None,
        "dispatcher": dispatcher,
        "bm25_indexer": None,
        "_repo_search_backends": {},
    }.items():
        monkeypatch.setattr(gateway, name, value)
    monkeypatch.setattr(gateway.app.state, "auth_manager", auth, raising=False)
    user = asyncio.run(
        auth.create_user("reader", "Account-Pass-123!", email="r@test.local", role=UserRole.ADMIN)
    )
    client = TestClient(gateway.app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {asyncio.run(auth.create_access_token(user))}"
    resolver = SimpleNamespace(classify=lambda _: ready, resolve=lambda _: ctx)

    def call(handler, **arguments):
        answer = asyncio.run(
            handler(arguments=arguments, dispatcher=dispatcher, repo_resolver=resolver)
        )
        return json.loads(answer[0].text)

    return SimpleNamespace(
        ctx=ctx,
        store=store,
        root=root,
        dispatcher=dispatcher,
        client=client,
        resolver=resolver,
        search=lambda query, **a: call(handle_search_code, query=query, **a),
        lookup=lambda symbol: call(handle_symbol_lookup, symbol=symbol),
        restrict=lambda name="open": monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(root / name)),
    )


@pytest.fixture
def index(built, monkeypatch):
    served = _serve(monkeypatch, SimpleNamespace(**vars(built[0])), built[1])
    yield served
    served.client.close()


@pytest.fixture
def variants(tmp_path, monkeypatch):
    """Serve indexes of the same files in ``open`` and other files outside, one after the other."""
    served = []

    def each(allowed, *others):
        for hidden in others:
            files = _build(tmp_path / str(len(served)), hidden + allowed)
            served.append(_serve(monkeypatch, *files))
            served[-1].restrict()
            yield served[-1]

    yield each
    for one in served:
        one.client.close()
        one.dispatcher.shutdown()


@pytest.fixture
def single_store(index, monkeypatch, tmp_path):
    """The gateway without a registry: one store, searched by its own BM25 indexer."""
    path = tmp_path / "copy.db"
    with index.store._get_connection() as source, closing(sqlite3.connect(path)) as target:
        source.backup(target)
    store = index.ctx.sqlite_store = SQLiteStore(str(path), PathResolver(index.root))
    bm25 = BM25Indexer(store)
    for name in [f"closed/a{number:02}.py" for number in range(HIDDEN)] + list(OPEN):
        body = (index.root / name).read_text(encoding="utf-8")
        bm25.add_document(str(index.root / name), body, {"language": "python"})
    index.ctx.repo_id = gateway._FALLBACK_REPO_ID
    monkeypatch.setattr(gateway, "sqlite_store", store)
    monkeypatch.setattr(gateway, "bm25_indexer", bm25)
    monkeypatch.setattr(gateway, "hybrid_search", HybridSearch(storage=store, bm25_indexer=bm25))


def _names(rows) -> list[str]:
    rows = rows if isinstance(rows, list) else rows["results"]
    return ["/".join(row["file"].split("/")[-2:]) for row in rows]


# A definition inside the roots is found, whatever else has the same name


def test_symbol_lookup_chooses_among_the_definitions_that_may_be_shown(index):
    def count():
        return index.dispatcher.lookup(index.ctx, "shared").get("match_count")

    assert index.lookup("shared")["defined_in"].endswith("closed/a00.py")
    assert count() == HIDDEN + 2

    index.restrict()
    assert index.lookup("shared")["defined_in"].endswith(OPEN[0])
    assert count() == 2

    index.restrict(OPEN[1])
    assert index.lookup("shared")["defined_in"].endswith(OPEN[1])
    assert count() is None


def test_symbol_route_chooses_among_the_definitions_that_may_be_shown(index, monkeypatch):
    kept: dict[str, object] = {}

    async def get(kind, **params):
        return kept.get(json.dumps(params, default=str))

    async def put(kind, result, **params):
        kept[json.dumps(params, default=str)] = result

    cache = Mock(config=SimpleNamespace(enabled=True), get_cached_result=get, cache_result=put)
    monkeypatch.setattr(gateway, "query_cache", cache)

    def shown():
        return index.client.get("/symbol?symbol=shared").json()["defined_in"]

    assert shown().endswith("closed/a00.py")
    index.restrict()
    # Neither the fresh answer nor one kept from other roots hides the allowed definition.
    assert shown().endswith(OPEN[0])
    index.restrict(OPEN[1])
    assert shown().endswith(OPEN[1])
    assert shown().endswith(OPEN[1])


# The limit counts files that may be shown


@pytest.mark.parametrize(
    "query, options",
    [
        ("needle", {}),
        ("needle needle", {}),
        ("def shared", {}),
        ("needle", {"fuzzy": True}),
        ("needle", {"source_type": "friction"}),
    ],
)
def test_search_code_fills_the_limit_from_the_allowed_files(index, query, options):
    if options.get("fuzzy"):
        query = "shared"
    before = _names(index.search(query, limit=2, **options))
    assert len(before) == 2 and not set(before) & set(OPEN)

    index.restrict()
    assert sorted(_names(index.search(query, limit=2, **options))) == list(OPEN)
    assert len(_names(index.search(query, limit=1, **options))) == 1


@pytest.mark.parametrize("mode", ["auto", "classic", "bm25", "fuzzy", "hybrid"])
def test_the_search_route_fills_the_limit_from_the_allowed_files(index, mode):
    query = "shared" if mode == "fuzzy" else "needle"

    def search(limit):
        answer = index.client.get(f"/search?q={query}&mode={mode}&limit={limit}")
        assert answer.status_code == 200, answer.text
        return _names(answer.json())

    assert len(search(2)) == 2 and not set(search(2)) & set(OPEN)
    index.restrict()
    assert sorted(search(2)) == list(OPEN)
    assert len(search(1)) == 1


@pytest.mark.parametrize("mode", ["bm25", "hybrid"])
def test_the_single_store_search_fills_the_limit_too(index, single_store, mode):
    def search():
        return _names(index.client.get(f"/search?q=needle&mode={mode}&limit=2").json())

    assert len(search()) == 2 and not set(search()) & set(OPEN)
    index.restrict()
    assert sorted(search()) == list(OPEN)


@pytest.mark.parametrize("filtered", [False, True])
def test_vector_search_fills_the_limit_from_the_allowed_files(index, filtered):
    names = [f"closed/a{n:02}.py" for n in range(HIDDEN)] + list(OPEN)

    def nearest(query, limit, source_chunk_ids=None, paths=None):
        rows = [
            {"relative_path": n, "chunk_id": n, "line": 1, "score": 1 - i / 100}
            for i, n in enumerate(names)
            if n in (source_chunk_ids or paths or names)
        ]
        return rows[:limit]

    filters = {"source_type": "friction"} if filtered else {}

    def search():
        rows = index.dispatcher._semantic_matches(
            index.ctx, SimpleNamespace(search=nearest), "needle", 2, filters, False
        )
        return _names(rows)

    assert search() == names[:2]
    index.restrict()
    assert search() == list(OPEN)


def test_a_reranker_sees_only_files_that_may_be_shown(index, monkeypatch):
    seen: list[str] = []

    class Reranker:
        def rerank(self, query, rows, top_k):
            seen.extend(row["file"] for row in rows)
            return rows[:top_k]

    monkeypatch.setattr(index.dispatcher, "_reranker", Reranker())
    monkeypatch.setattr(index.dispatcher, "_reranker_type", "fixture")
    index.restrict()
    assert len(index.search("needle", limit=1)) == 1
    assert seen and all("/open/" in path for path in seen)


def test_without_roots_a_search_reads_the_same_rows_as_before(index, monkeypatch):
    limits: list[int] = []
    read = index.store.search_bm25
    monkeypatch.setattr(
        index.store, "search_bm25", lambda *a, **k: limits.append(k["limit"]) or read(*a, **k)
    )
    index.search("needle", limit=20)
    index.client.get("/search?q=needle&mode=bm25&limit=20")
    assert limits == [160, 20]


def test_with_roots_there_is_one_read_whose_size_depends_on_no_hit(monkeypatch, tmp_path):
    asked: list[int] = []

    def fetch(limit):
        asked.append(limit)
        return [{"file": f"{folder}/code.py"} for _ in range(limit // 2)]

    folder = "closed"
    assert len(shown_hits(fetch, 4, tmp_path)) == 2
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path / "open"))
    assert shown_hits(fetch, 2, tmp_path) == []
    folder = "open"
    assert len(shown_hits(fetch, 2, tmp_path)) == 2
    assert len(shown_hits(fetch, MAX_CANDIDATES + 2, tmp_path)) == MAX_CANDIDATES // 2 + 1
    assert asked == [4, MAX_CANDIDATES, MAX_CANDIDATES, MAX_CANDIDATES + 2]


def test_a_search_with_roots_reads_the_index_once(index, monkeypatch):
    """Nothing is left to read when the caller is gone after the first read."""
    limits: list[int] = []
    read = index.store.search_bm25
    monkeypatch.setattr(
        index.store, "search_bm25", lambda *a, **k: limits.append(k["limit"]) or read(*a, **k)
    )
    index.restrict()
    index.search("needle", limit=2)
    index.client.get("/search?q=needle&mode=bm25&limit=2")
    index.client.get("/search?q=needle&mode=hybrid&limit=2")
    assert limits == [MAX_CANDIDATES] * 3


# An answer does not depend on what the other files contain


def test_an_answer_does_not_tell_whether_another_file_has_the_word(index):
    index.restrict()

    def answers(word):
        found = [index.search(word), index.lookup(word)]
        for path in (
            f"/symbol?symbol={word}",
            f"/search?q={word}&mode=bm25",
            f"/search?q={word}&mode=hybrid",
            f"/search?q={word}&mode=classic",
            f"/search/term/{word}/stats",
            f"/search/term/{word[:7]}*/stats",
            f"/graph/search?q={word}",
        ):
            answer = index.client.get(path)
            assert answer.status_code == 200, answer.text
            found.append(answer.json())
        return json.dumps(found).replace(word, "?").replace(word[:7], "?")

    assert index.store.get_symbol("secretword")
    assert answers("secretword") == answers("absentword")


@pytest.mark.parametrize("alone", [False, True])
def test_term_statistics_count_only_files_that_may_be_shown(index, request, alone):
    if alone:
        request.getfixturevalue("single_store")

    def statistics():
        answer = index.client.get("/search/term/needle/stats")
        assert answer.status_code == 200, answer.text
        return answer.json()["statistics"]

    before = statistics()
    assert before["fts5"]["document_frequency"] == HIDDEN + 2
    assert before["fts5"]["total_documents"] == HIDDEN + 3
    if alone:
        assert before["bm25"]["document_frequency"] == HIDDEN + 2

    index.restrict()
    after = statistics()
    assert after["fts5"]["document_frequency"] == after["fts5"]["total_documents"] == 2
    length = len((index.root / OPEN[0]).read_text(encoding="utf-8"))
    assert after["fts5"]["average_document_length"] == length
    assert set(after["fts5"]) == set(before["fts5"])
    if alone:
        assert after["bm25"]["document_frequency"] == after["bm25"]["total_documents"] == 2
        assert set(after["bm25"]) == set(before["bm25"])


@pytest.mark.parametrize("word", ["needle", "absentword"])
def test_an_empty_answer_says_that_the_roots_apply(index, word):
    """The sentence depends on the setting alone."""
    before = index.search("absentword")["message"], index.lookup("absentword")["message"]
    assert "MCP_ALLOWED_ROOTS" not in "".join(before)

    index.restrict("nothing")
    assert "MCP_ALLOWED_ROOTS" in index.search(word)["message"]
    assert "MCP_ALLOWED_ROOTS" in index.lookup(word)["message"]


def _answers(index, query, limit, *, modes, **options):
    """What STDIO and HTTP answer, reduced to names and in order."""
    found = {"stdio": _names(index.search(query, limit=limit, **options))}
    for mode in modes:
        answer = index.client.get("/search", params=dict(q=query, mode=mode, limit=limit))
        assert answer.status_code == 200, answer.text
        found[mode] = _names(answer.json())
    return found


def test_a_similar_name_in_another_file_changes_no_fuzzy_answer(variants):
    allowed = [
        ("open/a.py", "a = 1\n", ["rotate_master_codx", "rotate_master_cody"]),
        ("open/b.py", "b = 1\n", ["rotate_mast"]),
    ]
    similar = [("closed/c.py", "c = 1\n", ["rotate_master_code"])]
    other = [("closed/c.py", "c = 1\n", ["unrelated"])]
    plain, hinted = (
        _answers(one, "rotate_master_code", 2, modes=("fuzzy", "hybrid"), fuzzy=True)
        for one in variants(allowed, other, similar)
    )
    assert plain == hinted
    assert plain["stdio"] == plain["fuzzy"] == ["open/a.py", "open/b.py"]


def test_another_file_with_one_of_the_words_hides_no_allowed_file(variants):
    allowed = [(f"open/b{n:02}.py", "alpha beta\n", []) for n in range(30)]
    allowed += [(f"open/c{n:02}.py", "alpha\n", []) for n in range(29)]
    allowed += [("open/alpha.py", "alpha " + "plain words " * 40 + "\n", [])]
    plain, hinted = (
        _answers(one, "alpha beta", 5, modes=("classic",))
        for one in variants(
            allowed, [("closed/x.py", "gamma\n", [])], [("closed/x.py", "alpha\n", [])]
        )
    )
    assert plain == hinted
    assert plain["stdio"][0] == plain["classic"][0] == "open/alpha.py"


def test_other_records_do_not_change_the_order_of_a_filtered_search(variants):
    allowed = [("open/x.py", "needle\n", []), ("open/y.py", "needle needle other words\n", [])]
    many = [(f"closed/n{n:02}.py", "needle\n", []) for n in range(20)]
    scores = [
        [
            (row["file"].rsplit("/", 1)[1], row["score"])
            for row in one.dispatcher.search(one.ctx, "needle", source_type="friction", limit=5)
        ]
        for one in variants(allowed, [("closed/x.py", "gamma\n", [])], many)
    ]
    assert scores[0] == scores[1] and len(scores[0]) == 2


def test_graph_search_gives_no_score_when_the_roots_apply(index):
    def rows():
        answer = index.client.get("/graph/search?q=needle")
        assert answer.status_code == 200, answer.text
        return answer.json()["search_results"]

    assert rows() and all("score" in row for row in rows())
    index.restrict()
    assert len(rows()) == 2 and not any("score" in row for row in rows())


def test_hotspots_are_counted_after_the_roots(index, monkeypatch):
    nodes = [{"file": str(index.root / name)} for name in ("closed/a00.py", *OPEN)]
    monkeypatch.setattr(index.dispatcher, "get_code_hotspots", lambda ctx, top_n: nodes[:top_n])
    assert index.client.get("/graph/hotspots?top_n=1").json()["hotspots"] == nodes[:1]
    index.restrict()
    assert index.client.get("/graph/hotspots?top_n=1").json()["hotspots"] == nodes[1:2]


def test_a_plugin_definition_outside_the_roots_does_not_end_the_lookup(index, monkeypatch):
    def plugin(name):
        found = {"symbol": "ghost", "kind": "function", "defined_in": str(index.root / name)}
        return SimpleNamespace(getDefinition=lambda symbol: found)

    plugins = [plugin("closed/a00.py"), plugin(OPEN[0])]
    registry = SimpleNamespace(plugins_for=lambda repo_id: plugins)
    monkeypatch.setattr(index.dispatcher, "_plugin_set_registry", registry)
    monkeypatch.setattr(index.dispatcher, "_fallback_extension", lambda ctx, symbol: ".py")
    assert index.dispatcher.lookup(index.ctx, "ghost")["defined_in"].endswith("closed/a00.py")
    index.restrict()
    assert index.dispatcher.lookup(index.ctx, "ghost")["defined_in"].endswith(OPEN[0])


# Vector search looks only at files that may be shown


@pytest.fixture
def vectors(monkeypatch, tmp_path):
    """Give an index a real vector reader over an in-memory Qdrant.

    ``points`` are a file, the number of its chunk and the similarity to every query.
    """
    provider = SimpleNamespace(
        provider_name="openai_compatible",
        embed=lambda texts, input_type="document": [[1.0, 0.0] for _ in texts],
    )
    monkeypatch.setattr(semantic_indexer, "create_embedding_provider", lambda *a, **k: provider)
    monkeypatch.setattr(
        semantic_indexer.SemanticIndexer, "_ensure_collection", lambda self, **k: None
    )

    def connect(self, path):
        self._qdrant_available, self._connection_mode = True, "memory"
        return QdrantClient(":memory:")

    monkeypatch.setattr(semantic_indexer.SemanticIndexer, "_init_qdrant_client", connect)

    def attach(index, points):
        reader = semantic_indexer.SemanticIndexer(
            staging=True,
            sqlite_store=index.store,
            qdrant_path=":memory:",
            metadata_file=str(tmp_path / "vectors.json"),
        )
        reader.qdrant.create_collection(
            reader.collection,
            vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE),
        )
        batch = []
        for number, (name, part, similarity) in enumerate(points):
            chunk = f"{name}:file-summary" if part is None else f"{name}:part:{part}:9"
            payload = {
                "relative_path": name,
                "file": str(index.root / name),
                "chunk_id": chunk,
                **({} if part is None else {"source_chunk_id": name}),
                "content": "words",
                "line": 1,
            }
            vector = [similarity, (1 - similarity**2) ** 0.5]
            batch.append(models.PointStruct(id=number, vector=vector, payload=payload))
        reader.qdrant.upsert(reader.collection, batch)
        profile = reader.semantic_profile.profile_id
        with index.store._get_connection() as conn:
            conn.executemany(
                "INSERT INTO semantic_points (profile_id, chunk_id, point_id, collection) "
                "VALUES (?, ?, ?, ?)",
                [(profile, p.payload["chunk_id"], p.id, reader.collection) for p in batch],
            )

        seen = []
        ask = reader.qdrant.query_points

        def query_points(**kwargs):
            answer = ask(**kwargs)
            seen.extend(point.payload.get("relative_path") for point in answer.points)
            return answer

        monkeypatch.setattr(reader.qdrant, "query_points", query_points)
        return reader, seen

    return attach


def _dispatched(index, reader, query, limit):
    return _names(index.dispatcher._semantic_matches(index.ctx, reader, query, limit, {}, False))


def _fused(index, reader, query, limit):
    config = HybridSearchConfig(
        enable_bm25=False, enable_fuzzy=False, individual_limit=limit, cache_results=False
    )
    engine = HybridSearch(
        index.store, semantic_indexer=reader, config=config, workspace_root=index.root
    )
    rows = asyncio.run(engine.search(query, limit=limit))
    return ["/".join(row["filepath"].split("/")[-2:]) for row in rows]


@pytest.mark.parametrize("ask", [_dispatched, _fused])
@pytest.mark.parametrize("query", ["how are words kept", "def deep_words(value)"])
def test_vectors_of_other_files_take_no_places(variants, vectors, ask, query):
    names = [f"open/f{n:02}.py" for n in range(12)] + ["open/deep_words.py"]
    allowed = [(name, "words\n", []) for name in names]
    points = [(name, part, 0.9 - n / 50) for n, name in enumerate(names) for part in range(4)]
    points.append(("open/deep_words.py", None, 0.65))
    hidden = [(f"closed/h{n:02}.py", "words\n", []) for n in range(12)]
    near = [(name, part, 0.99) for name, _, _ in hidden for part in range(100)]
    far = [(name, part, -0.99) for name, _, _ in hidden for part in range(100)]
    found = []
    for one, others in zip(variants(allowed, [], hidden, hidden), ([], far, near)):
        reader, seen = vectors(one, others + points)
        found.append([ask(one, reader, query, limit) for limit in (1, 3, 13)])
        assert seen and all(name.startswith("open/") for name in seen)
    assert found[0] == found[1] == found[2]
    assert sorted(found[0][2]) == sorted(names)


def test_vectors_are_asked_for_as_before_unless_a_file_is_left_out(index):
    calls = []
    reader = SimpleNamespace(search=lambda **options: calls.append(options) or [])
    index.dispatcher._semantic_matches(index.ctx, reader, "needle", 2, {}, False)
    index.restrict(".")
    index.dispatcher._semantic_matches(index.ctx, reader, "needle", 2, {}, False)
    assert calls[0] == calls[1] and set(calls[0]) == {"query", "limit"}


def test_a_vector_query_names_the_paths_that_may_be_shown(index):
    calls = []
    reader = SimpleNamespace(search=lambda **options: calls.append(options) or [])
    index.restrict()
    index.dispatcher._semantic_matches(index.ctx, reader, "needle", 2, {}, False)
    assert sorted(calls[0].pop("paths")) == list(OPEN)
    assert set(calls[0]) == {"query", "limit"}

    # Two repositories in one store can use the same path. It names files of both.
    with index.store._get_connection() as conn:
        other = conn.execute(
            "INSERT INTO repositories (path, name) VALUES ('/elsewhere', 'other')"
        ).lastrowid
        added = conn.execute(
            "INSERT INTO files (repository_id, path, relative_path) VALUES (?, ?, ?)",
            (other, "/elsewhere/open/y.py", OPEN[0]),
        ).lastrowid
    try:
        index.dispatcher._semantic_matches(index.ctx, reader, "needle", 2, {}, False)
    finally:
        with index.store._get_connection() as conn:
            conn.execute("DELETE FROM files WHERE id = ?", (added,))
            conn.execute("DELETE FROM repositories WHERE id = ?", (other,))
    assert calls[1]["paths"] == [OPEN[1]]


@pytest.mark.parametrize("query", ["how are words kept", "def deep_words(value)"])
def test_paths_and_chunk_ids_select_the_same_vectors(variants, vectors, query):
    names = [f"open/f{n}.py" for n in range(5)] + ["open/deep_words.py"]
    hidden = [(f"closed/h{n}.py", "words\n", []) for n in range(5)]
    points = [(name, part, 0.9 - n / 50) for n, name in enumerate(names) for part in range(4)]
    points += [(name, part, 0.99) for name, _, _ in hidden for part in range(100)]
    [one] = variants([(name, "words\n", []) for name in names], hidden)
    reader, _ = vectors(one, points)
    for limit in (1, 3, 6):
        by_path = reader.search(query, limit, paths=names)
        assert by_path == reader.search(query, limit, source_chunk_ids=names)
        assert len(by_path) == limit
    assert reader.search(query, 3, paths=[]) == []


def test_every_vector_carries_the_path_of_its_file(variants, vectors, monkeypatch):
    """Also after a move, and for vectors that have no chunk ID."""
    names = ("open/a.py", "open/b.py", "open/guide.md", "closed/c.py", "closed/guide.md")
    [one] = variants([(name, "# Words\n\nwords\n", []) for name in names], [])
    reader, _ = vectors(one, [])
    monkeypatch.setattr(reader, "path_resolver", PathResolver(one.root))
    monkeypatch.setattr(reader, "_prepare_for_writes", lambda: None)
    for name in names:
        path = one.root / name
        if name.endswith(".md"):
            reader.index_document(path)
            continue
        reader.index_symbol(str(path), "words", "function", "words()", 1, (1, 1))
        prep = reader._prepare_file_for_indexing(path)
        reader._store_file_embeddings(path, prep, [[1.0, 0.0]] * len(prep["embedding_inputs"]))

    def paths():
        kept = reader.qdrant.scroll(reader.collection, limit=1000)[0]
        assert len(kept) > len(names)
        return {point.payload.get("relative_path") for point in kept}

    def found():
        rows = one.dispatcher._semantic_matches(one.ctx, reader, "words", 20, {}, False)
        return set(_names(rows))

    assert paths() == set(names)
    assert found() == {"open/a.py", "open/b.py", "open/guide.md"}

    with one.store._get_connection() as conn:
        [repository] = conn.execute("SELECT id FROM repositories").fetchall()
    for old, new in (("open/a.py", "closed/a.py"), ("closed/c.py", "open/c.py")):
        assert one.store.move_file(old, new, repository["id"], "hash")
        # Until the vectors follow, no answer uses the old path.
        assert not {old, new} & found()
        assert reader.move_file(one.root / old, one.root / new)
    assert paths() == {"closed/a.py", "open/c.py", *names[1:3], names[4]}
    assert found() == {"open/c.py", "open/b.py", "open/guide.md"}


def test_a_vector_without_a_path_is_not_shown(variants, vectors):
    allowed = [("open/a.py", "words\n", []), ("open/b.py", "words\n", [])]
    [one] = variants(allowed, [("closed/c.py", "words\n", [])])
    reader, _ = vectors(
        one, [("closed/c.py", 0, 0.9), ("open/a.py", 0, 0.8), ("open/b.py", 0, 0.7)]
    )
    reader.qdrant.delete_payload(reader.collection, keys=["relative_path"], points=[0, 1])
    assert _dispatched(one, reader, "words", 2) == ["open/b.py"]


# The simple dispatcher and the Python client follow the same rules


@pytest.fixture
def simple(index, monkeypatch):
    return _serve(monkeypatch, index.ctx, SimpleDispatcher())


def _python_client(index):
    client = IndexItClient(workspace_root=index.root)
    client._dispatcher, client._repo_resolver = index.dispatcher, index.resolver
    return SimpleNamespace(
        search=lambda query, **options: client.search_code(ClientSearchOptions(query, **options)),
        lookup=client.symbol_lookup,
    )


def test_the_simple_dispatcher_chooses_among_the_files_that_may_be_shown(simple):
    client = _python_client(simple)

    def answers():
        return (
            _names(simple.search("needle", limit=2)),
            _names([{"file": hit.file} for hit in client.search("needle", limit=2).results]),
            simple.lookup("shared")["defined_in"],
            client.lookup("shared").defined_in,
        )

    assert all("open/" not in str(answer) for answer in answers())
    simple.restrict()
    stdio, python, *definitions = answers()
    assert sorted(stdio) == sorted(python) == list(OPEN)
    assert all(path.endswith(OPEN[0]) for path in definitions)


@pytest.mark.parametrize("word", ["needle", "absentword"])
def test_the_python_client_says_that_the_roots_apply(index, word):
    client = _python_client(index)
    assert client.search("absentword").message == "No results found in index"

    index.restrict("nothing")
    for message, stdio in (
        (client.search(word).message, index.search(word)["message"]),
        (client.lookup(word).message, index.lookup(word)["message"]),
    ):
        assert message == stdio
        assert message.count("MCP_ALLOWED_ROOTS") == 1


def test_the_performance_wrapper_knows_the_base_of_relative_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(MCPClientWrapper, "_make_ctx", lambda self: None)
    wrapper = MCPClientWrapper(str(tmp_path / "code_index.db"))
    assert wrapper.hybrid_search.workspace_root == tmp_path
