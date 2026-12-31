"""Gateway maintenance changes the selected generation or refuses (#165).

``POST /search/optimize`` and ``POST /search/rebuild`` used the startup-global
store whatever repository was selected, and held no writer lock, so a staged
rebuild could snapshot before the maintenance commit and drop the write.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import mcp_server.gateway as gateway
from mcp_server.cache import CacheManagerFactory, QueryCacheConfig, QueryResultCache
from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.indexer.bm25_indexer import BM25Indexer
from mcp_server.indexer.hybrid_search import HybridSearch, HybridSearchConfig
from mcp_server.indexing import lock_registry
from mcp_server.indexing.lock_registry import writer_lock_held
from mcp_server.storage.search_readers import GenerationBM25
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.fuzzy_indexer import FuzzyIndexer
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git

OPTIMIZE = "/search/optimize"
REBUILD = "/search/rebuild"
WAIT = 30


def _seed(name: str) -> dict[str, str]:
    # One transaction per file leaves one FTS segment each, for optimize to merge.
    return {f"{name}_{i}.py": f"def {name}_token_{i}():\n    return {i}\n" for i in range(3)}


def _state(path) -> dict:
    """Read what the two routes can change, without opening a SQLiteStore."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return {
            "segments": conn.execute("SELECT COUNT(DISTINCT segid) FROM fts_code_idx").fetchone()[
                0
            ],
            "trigrams": conn.execute("SELECT COUNT(*) FROM symbol_trigrams").fetchone()[0],
            "fts": conn.execute("SELECT file_id, content FROM fts_code ORDER BY rowid").fetchall(),
            "tables": conn.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall(),
        }


def _drop_trigrams(path) -> None:
    """Damage the fuzzy index so a rebuild has a visible effect."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM symbol_trigrams")
        conn.commit()


def _maintained(state: dict, endpoint: str) -> bool:
    return state["segments"] == 1 if endpoint == OPTIMIZE else state["trigrams"] > 0


def _client() -> TestClient:
    """Mount the maintenance and query routes, with their access check satisfied."""
    app = FastAPI()
    for path, route, method in (
        (OPTIMIZE, gateway.optimize_search_indexes, "POST"),
        (REBUILD, gateway.rebuild_search_indexes, "POST"),
        ("/search", gateway.search, "GET"),
        ("/symbol", gateway.symbol, "GET"),
    ):
        app.add_api_route(path, route, methods=[method])
        user = inspect.signature(route).parameters["current_user"].default
        app.dependency_overrides[user.dependency] = lambda: SimpleNamespace(username="admin")
    return TestClient(app)


@pytest.fixture
def global_store(tmp_path, monkeypatch):
    """Install a startup-global store that belongs to no registered repository."""
    root = tmp_path / "global"
    root.mkdir()
    store = SQLiteStore(str(root / "code_index.db"))
    repo = store.create_repository(str(root), "global")
    bm25 = BM25Indexer(store)
    for name, body in _seed("shared").items():
        (root / name).write_text(body)
        file_id = store.store_file(repo, root / name, name, language="python")
        store.store_symbol(file_id, body.split("(")[0][4:], "function", 1, 2)
        with store._get_connection() as conn:
            conn.execute("INSERT INTO fts_code(content, file_id) VALUES (?, ?)", (body, file_id))
        bm25.add_document(name, body)
    fuzzy = FuzzyIndexer(store)
    hybrid = HybridSearch(
        store,
        bm25_indexer=bm25,
        fuzzy_indexer=fuzzy,
        config=HybridSearchConfig(enable_semantic=False),
    )
    monkeypatch.setattr(gateway, "sqlite_store", store)
    monkeypatch.setattr(gateway, "bm25_indexer", bm25)
    monkeypatch.setattr(gateway, "fuzzy_indexer", fuzzy)
    monkeypatch.setattr(gateway, "hybrid_search", hybrid)
    monkeypatch.setattr(gateway, "_repo_search_backends", {})
    monkeypatch.setattr(gateway, "repo_resolver", None)
    yield store
    store.close()


@pytest.fixture
def two_repos(tmp_path, monkeypatch, global_store):
    """Two registered stores plus the distinct global one."""
    first, first_id = build_temp_repo(tmp_path, "first", seed_files=_seed("first"))
    second, second_id = build_temp_repo(tmp_path, "second", seed_files=_seed("second"))
    with boot_test_server(tmp_path, [first, second]) as server:
        monkeypatch.setattr(gateway, "repo_resolver", server.repo_resolver)
        index = {i: Path(server.registry.get(i).index_path) for i in (first_id, second_id)}
        for path in index.values():
            _drop_trigrams(path)
            assert _state(path)["segments"] > 1
        for repo_id in index:
            # Seeding opened these before a generation was recorded; warm them again.
            server.store_registry.get(repo_id)
        yield SimpleNamespace(
            server=server,
            manager=server.repo_resolver._index_manager,
            path=first,
            id=first_id,
            index=index[first_id],
            other_path=second,
            other_id=second_id,
            other_index=index[second_id],
            global_index=Path(global_store.db_path),
            client=_client(),
        )


def _select(repos) -> dict:
    return {"headers": {"X-Repo-Id": repos.id}}


def _refused(response, code: str, *, retryable: bool = True) -> dict:
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == code
    assert detail["mutation_performed"] is False
    assert detail["retryable"] is retryable
    return detail


def _copy_index(path: Path) -> Path:
    """Copy a database, WAL included, to a sibling that can replace it."""
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    return Path(shutil.copyfile(path, path.with_name("replacement.db")))


def _forbid_store_open(monkeypatch) -> None:
    def refuse(self, *args, **kwargs):
        raise AssertionError("maintenance opened a store before it was admitted")

    monkeypatch.setattr(SQLiteStore, "__init__", refuse)


# ---------------------------------------------------------------------------
# Target selection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
@pytest.mark.parametrize("selector", ["header", "query", "cwd"])
def test_only_the_selected_store_changes(two_repos, monkeypatch, endpoint, selector):
    repos = two_repos
    selected = {
        "header": {"headers": {"X-Repo-Id": repos.id}},
        "query": {"params": {"repository": str(repos.path)}},
        "cwd": {},
    }[selector]
    if selector == "cwd":
        monkeypatch.chdir(repos.path)
    before = _state(repos.index)
    other, unrelated = _state(repos.other_index), _state(repos.global_index)

    response = repos.client.post(endpoint, **selected)

    assert response.status_code == 200, response.text
    after = _state(repos.index)
    assert _maintained(after, endpoint)
    # Same indexed text, and no auxiliary tables added to a published generation.
    assert (after["fts"], after["tables"]) == (before["fts"], before["tables"])
    assert _state(repos.other_index) == other
    assert _state(repos.global_index) == unrelated


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_only_the_selected_stores_cache_is_cleared(two_repos, endpoint):
    repos = two_repos
    engines = {}
    for repo_id in (repos.id, repos.other_id):
        ctx = repos.server.repo_resolver.resolve_ready(repo_id)
        engines[repo_id] = gateway._search_backends_for_repo(ctx)[2]
        engines[repo_id]._result_cache["q"] = []
    gateway.hybrid_search._result_cache["q"] = []

    response = repos.client.post(endpoint, **_select(repos))

    assert response.status_code == 200, response.text
    if endpoint == OPTIMIZE:
        assert response.json()["results"] == {
            "bm25": "optimized",
            "fts5": "optimized",
            "hybrid_cache": "cleared",
        }
    assert engines[repos.id]._result_cache == {}
    assert "q" in engines[repos.other_id]._result_cache
    assert "q" in gateway.hybrid_search._result_cache


@pytest.mark.parametrize("index_type", ["fuzzy", "all"])
def test_fuzzy_rebuild_uses_the_indexed_generation_not_the_checkout(two_repos, index_type):
    repos = two_repos
    # git reports a clean tree, but the file on disk is not what was indexed.
    git(repos.path, "update-index", "--assume-unchanged", "first_0.py")
    (repos.path / "first_0.py").write_text("def unindexed_name():\n    pass\n")
    before = _state(repos.index)

    response = repos.client.post(REBUILD, params={"index_type": index_type}, **_select(repos))

    assert response.status_code == 200, response.text
    assert response.json()["results"]["fuzzy"] == "rebuilt"
    assert _state(repos.index)["fts"] == before["fts"]
    store = repos.server.store_registry.get(repos.id)
    assert store.search_symbols_fuzzy("first_token_0")[0]["name"] == "first_token_0"
    assert "unindexed_name" not in {r["name"] for r in store.search_symbols_fuzzy("unindexed_name")}


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_an_unresolved_selector_never_falls_back_to_the_global_store(
    two_repos, monkeypatch, tmp_path, endpoint
):
    repos = two_repos
    unrelated = _state(repos.global_index)
    response = repos.client.post(endpoint, params={"repository": "missing"})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unregistered_repository"
    # No selector outside every registered checkout: /search refuses this too.
    monkeypatch.chdir(tmp_path)
    response = repos.client.post(endpoint)
    assert response.status_code == 503
    assert "X-Repo-Id" in response.json()["detail"]["remediation"]
    # A registry that failed to load is not an empty one, so nothing is changed
    # with or without a selector.
    monkeypatch.setattr(gateway, "repo_resolver", None)
    for selected in (_select(repos), {}):
        response = repos.client.post(endpoint, **selected)
        assert response.status_code == 503
        remediation = response.json()["detail"]["remediation"]
        assert "MCP_REPO_REGISTRY" in remediation and "restart the gateway" in remediation
    assert _state(repos.global_index) == unrelated


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_a_detached_head_keeps_the_readiness_advice(two_repos, monkeypatch, endpoint):
    """The gateway runs in a registered repository, so selecting one would not help."""
    repos = two_repos
    git(repos.path, "checkout", "-q", "--detach")
    monkeypatch.chdir(repos.path)
    before = _state(repos.index)
    response = repos.client.post(endpoint)
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "unregistered_repository"
    assert detail["readiness"]["repository_id"] == repos.id
    assert detail["remediation"] == detail["readiness"]["remediation"]
    assert "Restore the registered Git checkout" in detail["remediation"]
    assert _state(repos.index) == before


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_a_registered_repository_that_is_not_ready_is_refused(two_repos, endpoint):
    repos = two_repos
    (repos.path / "first_0.py").write_text("def changed():\n    pass\n")
    git(repos.path, "commit", "-qam", "move HEAD past the index")
    before = _state(repos.index)
    response = repos.client.post(endpoint, **_select(repos))
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "stale_commit"
    assert _state(repos.index) == before


# ---------------------------------------------------------------------------
# Ordering against a staged rebuild
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_publication_before_admission_refuses_the_superseded_target(
    two_repos, monkeypatch, endpoint, cold
):
    """Ordering 1: a same-commit rebuild publishes between preflight and the lock."""
    repos = two_repos
    published: dict = {}
    original = RepoResolver.generation_write_fence

    def fence_after_publication(self, repo_id, expected, repo_path):
        def publish():
            published["result"] = repos.manager.rebuild_repository_index(repos.id)

        rebuild = threading.Thread(target=publish)
        rebuild.start()
        rebuild.join(WAIT)
        assert not rebuild.is_alive()
        published["index"] = Path(repos.server.registry.get(repos.id).index_path)
        published["before"] = _state(published["index"])
        published["superseded"] = _state(repos.index)
        if cold:
            repos.server.store_registry.close(repos.id)
        _forbid_store_open(monkeypatch)
        return original(self, repo_id, expected, repo_path)

    monkeypatch.setattr(RepoResolver, "generation_write_fence", fence_after_publication)
    commit = repos.server.registry.get(repos.id).last_indexed_commit

    _refused(repos.client.post(endpoint, **_select(repos)), "generation_changed")

    assert published["result"].action == "full_index", published["result"]
    assert published["index"] != repos.index
    assert repos.server.registry.get(repos.id).last_indexed_commit == commit
    assert _state(published["index"]) == published["before"]
    assert _state(repos.index) == published["superseded"]


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_maintenance_holds_the_writer_lock_through_its_commit(two_repos, monkeypatch, endpoint):
    """Ordering 2: a rebuild waits for the commit, so its snapshot has the write."""
    repos = two_repos
    writing, release, snapshot = threading.Event(), threading.Event(), threading.Event()
    seen: dict = {}

    def pause_before_commit(owner, name, store_of):
        original = getattr(owner, name)

        def paused(self, *args, **kwargs):
            with store_of(self)._get_connection():
                original(self, *args, **kwargs)
                writing.set()
                assert release.wait(WAIT)

        monkeypatch.setattr(owner, name, paused)

    if endpoint == OPTIMIZE:
        pause_before_commit(SQLiteStore, "optimize_fts_tables", lambda store: store)
    else:
        # The base commit rebuilds through BM25Indexer; both reach the barrier.
        pause_before_commit(SQLiteStore, "rebuild_fts_tables", lambda store: store)
        pause_before_commit(BM25Indexer, "rebuild", lambda indexer: indexer.storage)

    original_snapshot = repos.manager._snapshot_active_generation

    def observe(active_path, *args):
        seen["state"] = _state(active_path)
        snapshot.set()
        return original_snapshot(active_path, *args)

    monkeypatch.setattr(repos.manager, "_snapshot_active_generation", observe)

    def maintain():
        seen["response"] = repos.client.post(endpoint, **_select(repos))

    def publish():
        seen["published"] = repos.manager.rebuild_repository_index(repos.id)

    maintenance, rebuild = threading.Thread(target=maintain), threading.Thread(target=publish)
    maintenance.start()
    try:
        assert writing.wait(WAIT)
        rebuild.start()
        assert not snapshot.wait(1.5), "the rebuild took its snapshot before the commit"
        assert not _maintained(_state(repos.index), endpoint)
    finally:
        release.set()
        maintenance.join(WAIT)
        if rebuild.ident is not None:
            rebuild.join(WAIT)
    assert not maintenance.is_alive() and not rebuild.is_alive()
    assert seen["response"].status_code == 200, seen["response"].text
    assert seen["published"].action == "full_index", seen["published"]
    assert _maintained(seen["state"], endpoint)


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_maintenance_during_a_live_same_commit_rebuild_is_refused(two_repos, monkeypatch, endpoint):
    repos = two_repos
    before = _state(repos.index)
    building, release = threading.Event(), threading.Event()
    original = repos.manager._snapshot_active_generation

    def hold(*args):
        building.set()
        assert release.wait(WAIT)
        return original(*args)

    monkeypatch.setattr(repos.manager, "_snapshot_active_generation", hold)
    rebuild = threading.Thread(target=repos.manager.rebuild_repository_index, args=(repos.id,))
    rebuild.start()
    try:
        assert building.wait(WAIT)
        # Reads keep being served, so the preflight alone does not refuse this.
        assert repos.server.repo_resolver.classify(repos.id).ready
        response = repos.client.post(endpoint, **_select(repos))
        after = _state(repos.index)
    finally:
        release.set()
        rebuild.join(WAIT)
    detail = _refused(response, "rebuild_in_progress")
    assert detail["readiness"]["rebuild"]["in_progress"] is True
    assert after == before


# ---------------------------------------------------------------------------
# Contention and file identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_contention_refuses_before_opening_a_cold_store(two_repos, monkeypatch, endpoint):
    repos = two_repos
    before = _state(repos.index)
    repos.server.store_registry.close(repos.id)
    held, release = threading.Event(), threading.Event()

    def write():
        with lock_registry.acquire(repos.id, repo_path=repos.path):
            held.set()
            release.wait(WAIT)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert held.wait(WAIT)
        with monkeypatch.context() as patch:
            _forbid_store_open(patch)
            _refused(repos.client.post(endpoint, **_select(repos)), "writer_busy")
        assert _state(repos.index) == before
        # Another repository has its own checkout lock.
        other = {"headers": {"X-Repo-Id": repos.other_id}}
        assert repos.client.post(endpoint, **other).status_code == 200
    finally:
        release.set()
        writer.join(WAIT)
    assert repos.client.post(endpoint, **_select(repos)).status_code == 200
    assert _maintained(_state(repos.index), endpoint)


@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_file_replaced_at_the_same_path_before_admission_is_refused(
    two_repos, monkeypatch, endpoint, cold
):
    repos = two_repos
    if cold:
        repos.server.store_registry.close(repos.id)
    original = RepoResolver.generation_write_fence

    def fence_after_replacement(self, *args):
        os.replace(_copy_index(repos.index), repos.index)
        _forbid_store_open(monkeypatch)
        return original(self, *args)

    before = _state(repos.index)
    monkeypatch.setattr(RepoResolver, "generation_write_fence", fence_after_replacement)
    _refused(repos.client.post(endpoint, **_select(repos)), "generation_changed")
    assert _state(repos.index) == before


def test_warm_store_whose_file_was_already_replaced_is_refused(two_repos):
    repos = two_repos
    os.replace(_copy_index(repos.index), repos.index)
    before = _state(repos.index)
    # The registry now requires a rebuild, so repeating the call cannot succeed.
    response = repos.client.post(OPTIMIZE, **_select(repos))
    _refused(response, "generation_changed", retryable=False)
    assert _state(repos.index) == before


def test_file_replaced_during_maintenance_is_not_reported_as_success(two_repos, monkeypatch):
    repos = two_repos
    replacement = _copy_index(repos.index)
    before = _state(replacement)
    original = SQLiteStore.optimize_fts_tables

    def replace_after(self, *args, **kwargs):
        original(self, *args, **kwargs)
        os.replace(replacement, repos.index)

    monkeypatch.setattr(SQLiteStore, "optimize_fts_tables", replace_after)
    _refused(repos.client.post(OPTIMIZE, **_select(repos)), "generation_changed")
    assert _state(repos.index) == before


@pytest.mark.parametrize("fault", ["replaced", "unreadable"])
def test_a_committed_change_is_never_reported_as_not_performed(two_repos, monkeypatch, fault):
    """The last check follows the commit, still under the writer lock."""
    repos = two_repos
    original = RepoResolver._still_targets
    checks = []
    committed = []
    ctx = repos.server.repo_resolver.resolve_ready(repos.id)
    engine = gateway._search_backends_for_repo(ctx)[2]
    engine._result_cache["q"] = []

    def check(self, target):
        checks.append(writer_lock_held(repos.path))
        if len(checks) != 3:
            return original(self, target)
        # Recorded here and asserted below: the caller catches what this raises.
        committed.append(_state(repos.index))
        if fault == "unreadable":
            raise OSError("synthetic registry failure")
        os.replace(_copy_index(repos.index), repos.index)
        return original(self, target)

    monkeypatch.setattr(RepoResolver, "_still_targets", check)
    response = repos.client.post(OPTIMIZE, **_select(repos))
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["mutation_performed"] is True
    assert "The change was committed" in detail["message"]
    assert [_maintained(state, OPTIMIZE) for state in committed] == [True]
    # Three checks under the lock; the last one only explains the refusal.
    assert checks == [True, True, True, False]
    assert engine._result_cache == {}


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_a_refusal_names_a_moved_head(two_repos, monkeypatch, endpoint):
    """The generation is unchanged, but the checkout moved past it."""
    repos = two_repos
    original = RepoResolver.generation_write_fence

    def fence_after_commit(self, *args):
        (repos.path / "first_0.py").write_text("def changed():\n    pass\n")
        git(repos.path, "commit", "-qam", "move HEAD past the index")
        return original(self, *args)

    before = _state(repos.index)
    monkeypatch.setattr(RepoResolver, "generation_write_fence", fence_after_commit)
    response = repos.client.post(endpoint, **_select(repos))
    detail = _refused(response, "stale_commit", retryable=False)
    assert "Run `mcp-index repository sync` to update" in detail["message"]
    assert _state(repos.index) == before


@pytest.mark.parametrize("endpoint", [OPTIMIZE, REBUILD])
def test_a_refusal_names_an_unreadable_registry(two_repos, monkeypatch, endpoint, caplog):
    repos = two_repos
    registry = repos.server.registry.registry_path
    content = registry.read_bytes()
    original = RepoResolver.generation_write_fence

    def fence_after_damage(self, *args):
        registry.write_text("{damaged")
        return original(self, *args)

    before = _state(repos.index)
    monkeypatch.setattr(RepoResolver, "generation_write_fence", fence_after_damage)
    try:
        response = repos.client.post(endpoint, **_select(repos))
    finally:
        registry.write_bytes(content)
    detail = _refused(response, "registry_unreadable", retryable=False)
    assert "MCP_REPO_REGISTRY" in detail["message"]
    assert "JSONDecodeError" in caplog.text
    assert _state(repos.index) == before


# ---------------------------------------------------------------------------
# Cached results
# ---------------------------------------------------------------------------


@pytest.fixture
def changing_results(two_repos, monkeypatch):
    """Cache real queries whose answer changes when maintenance runs."""
    repos = two_repos
    backend = CacheManagerFactory.create_memory_cache()
    asyncio.run(backend.initialize())
    monkeypatch.setattr(gateway, "query_cache", QueryResultCache(backend, QueryCacheConfig()))
    monkeypatch.setattr(gateway, "_maintenance_marks", {}, raising=False)
    answer = {"name": "before.py"}
    paused, resume = threading.Event(), threading.Event()
    resume.set()

    def rows(self, query, limit=20, **filters):
        found = answer["name"]
        paused.set()
        assert resume.wait(WAIT)
        return [{"filepath": found, "score": 1.0, "snippet": "x", "line": 1}]

    def lookup(ctx, symbol):
        return {
            "symbol": symbol,
            "kind": "function",
            "language": "python",
            "signature": "",
            "doc": None,
            "defined_in": answer["name"],
            "line": 1,
            "span": [1, 1],
        }

    monkeypatch.setattr(GenerationBM25, "search", rows)
    monkeypatch.setattr(gateway, "dispatcher", SimpleNamespace(lookup=lookup))
    monkeypatch.setattr(gateway, "metrics_collector", MagicMock())
    monkeypatch.setattr(gateway, "business_metrics", MagicMock())
    original = SQLiteStore.optimize_fts_tables

    def optimize(self, *args, **kwargs):
        original(self, *args, **kwargs)
        answer["name"] = "after.py"

    monkeypatch.setattr(SQLiteStore, "optimize_fts_tables", optimize)

    def query(mode, repo_id=repos.id):
        headers = {"X-Repo-Id": repo_id}
        if mode == "symbol":
            response = _client().get("/symbol", params={"symbol": "token"}, headers=headers)
            assert response.status_code == 200, response.text
            return Path(response.json()["defined_in"]).name
        response = _client().get("/search", params={"q": "zzqx", "mode": mode}, headers=headers)
        assert response.status_code == 200, response.text
        return Path(response.json()[0]["file"]).name

    return SimpleNamespace(repos=repos, query=query, answer=answer, paused=paused, resume=resume)


@pytest.mark.parametrize("mode", ["bm25", "hybrid", "symbol"])
def test_queries_after_maintenance_do_not_return_cached_results(changing_results, mode):
    case = changing_results
    assert case.query(mode) == "before.py"
    assert case.query(mode, case.repos.other_id) == "before.py"
    assert case.repos.client.post(OPTIMIZE, **_select(case.repos)).status_code == 200
    assert case.query(mode) == "after.py"
    # The other repository was not maintained, so its results stay cached.
    assert case.query(mode, case.repos.other_id) == "before.py"


@pytest.mark.parametrize("mode", ["bm25", "hybrid"])
def test_a_search_that_spans_maintenance_does_not_cache_its_old_result(changing_results, mode):
    case = changing_results
    case.resume.clear()
    seen = []
    running = threading.Thread(target=lambda: seen.append(case.query(mode)))
    running.start()
    try:
        assert case.paused.wait(WAIT)
        assert case.repos.client.post(OPTIMIZE, **_select(case.repos)).status_code == 200
    finally:
        case.resume.set()
        running.join(WAIT)
    assert seen == ["before.py"]
    assert case.query(mode) == "after.py"


def test_bm25_rebuild_repairs_only_the_text_index(two_repos):
    repos = two_repos
    with closing(sqlite3.connect(repos.index)) as conn:
        conn.execute("INSERT INTO fts_symbols(fts_symbols) VALUES('delete-all')")
        conn.commit()

    def hits():
        with closing(sqlite3.connect(repos.index)) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM fts_symbols WHERE fts_symbols MATCH 'first_token_0'"
            ).fetchone()[0]

    assert hits() == 0
    response = repos.client.post(REBUILD, params={"index_type": "bm25"}, **_select(repos))
    assert response.status_code == 200, response.text
    assert response.json()["results"] == {"bm25": "rebuilt"}
    assert hits() == 1
    assert _state(repos.index)["trigrams"] == 0


@pytest.mark.parametrize(
    "endpoint,name", [(OPTIMIZE, "optimize_fts_tables"), (REBUILD, "rebuild_fts_tables")]
)
def test_a_table_that_cannot_be_maintained_fails_the_request(
    two_repos, monkeypatch, endpoint, name
):
    repos = two_repos
    original = getattr(SQLiteStore, name)

    def damaged(self, *args, **kwargs):
        # Lenient maintenance logs this fault and carries on.
        with self._get_connection() as conn:
            conn.execute("DROP TABLE fts_code_data")
            original(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteStore, name, damaged)
    before = _state(repos.index)
    assert repos.client.post(endpoint, **_select(repos)).status_code == 500
    assert _state(repos.index) == before


def test_failed_rebuild_rolls_back_as_one_change(two_repos, monkeypatch):
    repos = two_repos
    before = _state(repos.index)
    original = SQLiteStore.rebuild_symbol_trigrams

    def fail(self):
        original(self)
        raise sqlite3.OperationalError("synthetic failure")

    monkeypatch.setattr(SQLiteStore, "rebuild_symbol_trigrams", fail)
    assert repos.client.post(REBUILD, **_select(repos)).status_code == 500
    assert _state(repos.index) == before


@pytest.mark.parametrize("name", ["optimize_fts_tables", "rebuild_fts_tables"])
def test_strict_fts_maintenance_reports_a_table_it_could_not_change(global_store, name):
    with global_store._get_connection() as conn:
        conn.execute("DROP TABLE fts_code_data")
    getattr(global_store, name)()
    with pytest.raises(sqlite3.Error):
        getattr(global_store, name)(strict=True)


# ---------------------------------------------------------------------------
# Unchanged behavior
# ---------------------------------------------------------------------------


def test_single_store_mode_is_unchanged(tmp_path, monkeypatch, global_store):
    monkeypatch.chdir(tmp_path / "global")
    client = _client()
    gateway.hybrid_search._result_cache["q"] = []
    with boot_test_server(tmp_path, []) as server:
        monkeypatch.setattr(gateway, "repo_resolver", server.repo_resolver)
        assert client.post(OPTIMIZE).json() == {
            "status": "success",
            "message": "Search indexes optimized successfully",
            "results": {"bm25": "optimized", "fts5": "optimized", "hybrid_cache": "cleared"},
        }
        assert gateway.hybrid_search._result_cache == {}
        assert _state(global_store.db_path)["segments"] == 1
        gateway.hybrid_search._result_cache["q"] = []
        body = client.post(REBUILD).json()
        assert gateway.hybrid_search._result_cache == {}
    assert body["status"] == "success"
    assert (body["results"]["bm25"], body["results"]["fuzzy"]) == ("rebuilt", "rebuilt")
    # This mode still re-reads the files on disk.
    assert set(gateway.fuzzy_indexer.index) == set(_seed("shared"))


def test_semantic_only_rebuild_needs_no_target(two_repos):
    repos = two_repos
    before = _state(repos.index)
    with lock_registry.acquire(repos.id, repo_path=repos.path):
        response = repos.client.post(REBUILD, params={"index_type": "semantic"}, **_select(repos))
    assert response.status_code == 200
    assert response.json()["results"] == {
        "semantic": "generation_scoped",
        "semantic_remediation": gateway._SEMANTIC_REBUILD_POINTER,
    }
    assert _state(repos.index) == before


def test_invalid_index_type_is_rejected_first(two_repos):
    response = two_repos.client.post(REBUILD, params={"index_type": "nope"})
    assert response.status_code == 400
