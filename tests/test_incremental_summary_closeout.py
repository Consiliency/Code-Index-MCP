"""Offline incremental closeout against the dispatcher and real SQLite rows."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.dispatcher.dispatcher_enhanced import IndexResultStatus
from mcp_server.indexing.change_detector import FileChange
from mcp_server.indexing.incremental_indexer import IncrementalIndexer, IncrementalStats
from tests.test_summary_decisions import _replace_database, offline, update  # noqa: F401


def _rows(db_path: str) -> list[tuple]:
    with closing(sqlite3.connect(db_path)) as db:
        return db.execute("SELECT is_authoritative, audit_metadata FROM chunk_summaries").fetchall()


@pytest.fixture
def vector_update(update, monkeypatch, request) -> tuple[Path, str, SimpleNamespace]:
    ctx, dispatcher, _, generations = update
    store = ctx.sqlite_store
    path = ctx.workspace_root / "price.py"
    path.write_bytes(b"def price(x): return x+1" + getattr(request, "param", b"\n"))
    assert not dispatcher.index_file(ctx, path).error
    old = store.find_chunk_at_line(path.name, 1)["chunk_hash"]
    store.upsert_semantic_point("fixture", old, 41, "collection")
    generations.clear()
    strict = dispatcher._get_semantic_indexer(ctx).index_files_batch
    calls = SimpleNamespace(batches=[], deletes=[], failures=0, switch=False)

    def batch(paths: list[Path], **kwargs) -> dict:
        calls.batches.append(paths)
        result = strict(paths, **kwargs)
        current = store.find_chunk_at_line(paths[0].name, 1)["chunk_hash"]
        assert store.admit_semantic_point_links([("fixture", current, 42, sem.collection)], {})
        return result

    def delete(points: list[int], *, collection: str) -> None:
        calls.deletes.append((collection, points))
        if len(calls.deletes) <= calls.failures:
            raise RuntimeError("Transient deletion failure")
        if calls.switch:
            ctx.registry_entry.index_generation = "g2"

    sem = SimpleNamespace(
        semantic_profile=SimpleNamespace(profile_id="fixture"),
        collection="collection",
        index_files_batch=batch,
        delete_remote_points=delete,
        cleanup_stale_semantic_artifacts=lambda **kwargs: {},
    )
    monkeypatch.setattr(dispatcher, "_get_semantic_indexer", lambda ctx: sem)
    monkeypatch.setattr(dispatcher, "_match_plugin", lambda *args: None)
    return path, old, calls


@pytest.mark.parametrize(
    ("fence", "failures", "mode"),
    [
        (False, 0, "enforce"),
        (True, 0, "enforce"),
        (False, 1, "enforce"),
        (True, 2, "enforce"),
        (False, 2, "off"),
    ],
)
def test_vector_closeout_replay(
    vector_update, update, offline, monkeypatch, fence: bool, failures: int, mode: str
) -> None:
    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, old, calls = vector_update
    # This point will be linked again before deletion, so only 41 is an orphan.
    store.upsert_semantic_point("fixture", old + ":part:0", 42, "collection")
    calls.failures = failures
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    if fence:
        _, writer, *_ = offline
        predict = writer.decision_fixture.predict

        async def change_generation(state: str) -> dict:
            ctx.registry_entry.index_generation = "g2"
            return await predict(state)

        writer.decision_fixture = replace(writer.decision_fixture, predict=change_generation)

    path.write_text("def price(x): return x + 1\n")
    change = FileChange(path.name, "modified")
    blocked = int(fence) + failures
    committed = None
    for attempt in range(blocked + 2):
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([change])
        assert (stats.errors, stats.files_indexed, stats.files_skipped) == (
            attempt < blocked,
            attempt == blocked,
            attempt > blocked,
        )
        assert indexer._closeout_marker(path.name).is_dir() == (attempt < blocked)
        assert bool(store.get_pending_vector_deletions()) == (attempt < blocked)
        assert store.search_bm25("price")[0]["relative_path"] == path.name
        assert store.get_symbol("price")[0]["line_start"] == 1
        if fence and attempt == 0:
            assert not _rows(store.db_path) and not calls.batches and not calls.deletes
            continue
        current = store.find_chunk_at_line(path.name, 1)["chunk_hash"]
        assert current != old and store.get_semantic_point_ids("fixture", [current]) == [42]
        summary = store.get_chunk_summary(current)
        assert summary["is_authoritative"]
        assert bool(summary["audit_metadata"].get("reuse")) == (not fence and mode == "enforce")
        committed = committed or summary
        assert summary == committed
    assert calls.batches == [[path]]
    assert calls.deletes == [("collection", [41])] * (failures + 1)
    assert len(requests) == int(mode == "enforce")
    assert len(generations) == int(fence or mode == "off")


@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize("volatile", [False, True])
def test_revert_during_preflight_outage_rebuilds_replaced_shard(
    vector_update, update, monkeypatch, mode: str, volatile: bool
) -> None:
    from mcp_server.setup import semantic_preflight

    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, _, calls = vector_update
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    calls.failures = 3
    a = "def price(x): return x + 1\n"
    b = "def price(x): return x + 2\n"
    marker = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)._closeout_marker(
        path.name
    )
    mkdir = Path.mkdir

    def deny_marker(self: Path, *args, **kwargs) -> None:
        if self == marker:
            raise PermissionError
        mkdir(self, *args, **kwargs)

    if volatile:
        monkeypatch.setattr(Path, "mkdir", deny_marker)

    def replay(expected: tuple[int, int, int], points: list[int]) -> dict:
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([FileChange(path.name, "modified")])
        assert (stats.errors, stats.files_indexed, stats.files_skipped) == expected
        assert indexer._pending_closeout(marker) == bool(stats.errors)
        assert marker.exists() == (bool(stats.errors) and not volatile)
        assert store.search_bm25("price")[0]["relative_path"] == path.name
        assert store.get_symbol("price")[0]["line_start"] == 1
        current = store.find_chunk_at_line(path.name, 1)["chunk_hash"]
        assert store.get_semantic_point_ids("fixture", [current]) == points
        summary = store.get_chunk_summary(current)
        assert summary["is_authoritative"]
        return summary

    path.write_text(a)
    blocked = (1, 0, 0)
    first = replay(blocked, [42])
    assert replay(blocked, [42]) == first
    assert len(calls.batches) == 1
    with monkeypatch.context() as patch:
        patch.setattr(
            semantic_preflight,
            "run_semantic_preflight",
            lambda **kw: SimpleNamespace(to_dict=lambda: {"can_write_semantic_vectors": False}),
        )
        for source in (b, a):
            path.write_text(source)
            committed = replay(blocked, [])
            assert len(store.get_pending_vector_deletions()) == 2
        assert replay(blocked, []) == committed
    assert not committed["audit_metadata"].get("reuse")
    assert len(generations) == 2 + int(mode == "off")
    counts = len(requests), len(generations)
    assert replay(blocked, [42]) == committed
    assert replay((0, 1, 0), [42]) == committed
    assert replay((0, 0, 1), [42]) == committed
    assert (len(requests), len(generations)) == counts
    assert calls.batches == [[path], [path]]
    assert calls.deletes == [("collection", [41])] * 4
    assert not store.get_pending_vector_deletions()


def test_failed_phase_invalidation_preserves_original_shard(
    vector_update, update, monkeypatch
) -> None:
    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, _, calls = vector_update
    calls.failures = 1
    source = "def price(x): return x + 1\n"
    path.write_text(source)
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    assert indexer._index_file(path.name) == "error"
    current = store.find_chunk_at_line(path.name, 1)["chunk_hash"]
    summary = store.get_chunk_summary(current)
    marker = indexer._closeout_marker(path.name)
    (phase,) = marker.iterdir()
    rmdir = Path.rmdir

    def refuse(self: Path) -> None:
        if self == phase:
            raise PermissionError
        rmdir(self)

    path.write_text("def price(x): return x + 2\n")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "rmdir", refuse)
        assert indexer._index_file(path.name) == "error"
    assert phase.is_dir() and len(store.get_pending_vector_deletions()) == 1
    assert store.get_semantic_point_ids("fixture", [current]) == [42]
    assert store.get_chunk_summary(current) == summary
    path.write_text(source)
    fresh = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    assert fresh._index_file(path.name) == "indexed"
    assert fresh._index_file(path.name) == "skipped"
    assert calls.batches == [[path]] and calls.deletes == [("collection", [41])] * 2
    assert len(requests) == 1 and not generations


@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize(
    ("action", "fault"),
    [
        ("modified", "first"),
        ("modified", "empty"),
        ("renamed", "first"),
        ("renamed", "empty"),
        ("modified", "retry"),
    ],
)
def test_enabled_lease_loss_requires_completed_batch(
    vector_update, update, monkeypatch, action: str, fault: str, mode: str
) -> None:
    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, old, calls = vector_update
    sem = dispatcher._get_semantic_indexer(ctx)
    original = store.get_chunk_summary(old)
    if action == "renamed":
        if fault == "first":
            # Retain a genuine pending orphan even before the move.
            assert store.admit_semantic_point_links([("fixture", old, 43, "collection")], {})
            store.upsert_semantic_point("fixture", f"{old}:part:1:1", 43, "collection")
            store.upsert_semantic_point("fixture", f"{path.name}:file-summary", 44, "collection")
        elif fault == "empty":
            store.delete_semantic_point_mappings("fixture", [old])
        target = path.rename(path.with_name("renamed.py"))
        change = FileChange(target.name, action, path.name)
    else:
        if fault == "empty":
            store.delete_semantic_point_mappings("fixture", [old])
        target = path
        path.write_text("def price(x): return x + 1\n")
        change = FileChange(path.name, action)
    calls.failures = int(fault == "retry")
    leases = []

    @contextmanager
    def lease(repo_id: str, *, ctx) -> Iterator[SimpleNamespace]:
        leases.append(repo_id)
        if len(leases) == calls.failures + 1:
            raise RuntimeError("Lease unavailable")
        yield sem

    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    monkeypatch.delattr(dispatcher, "_get_semantic_indexer")
    monkeypatch.setattr(dispatcher, "_semantic_enabled", True)
    registry = SimpleNamespace(lease=lease, _resolve=lambda *args: None)
    monkeypatch.setattr(dispatcher, "_semantic_registry", registry)
    blocked = 1 + calls.failures
    for attempt in range(blocked + 2):
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([change])
        assert stats.errors == (attempt < blocked)
        assert stats.files_indexed == (action == "modified" and attempt == blocked)
        assert stats.files_skipped == (action == "modified" and attempt > blocked)
        assert stats.files_moved == (action == "renamed" and attempt >= blocked)
        marker = indexer._closeout_marker(target.name)
        assert marker.is_dir() == (attempt < blocked)
        assert bool(store.get_pending_vector_deletions()) == (
            attempt < blocked and fault != "empty"
        )
        current = store.find_chunk_at_line(target.name, 1)["chunk_hash"]
        if attempt < blocked and fault != "retry":
            assert not list(marker.iterdir()) and not calls.batches
            continue
        assert store.get_semantic_point_ids("fixture", [current]) == [42]
        summary = store.get_chunk_summary(current)
        assert summary["is_authoritative"]
        if action == "renamed":
            assert summary == original
    assert calls.batches == [[target]]
    if action == "renamed" and fault == "first":
        assert not store.get_semantic_point_ids("fixture", [f"{path.name}:file-summary"])
        assert not store.get_semantic_point_ids("fixture", [f"{old}:part:1:1"])
        assert len(calls.deletes) == 1
        collection, deleted = calls.deletes[0]
        assert collection == "collection" and sorted(deleted) == [41, 43, 44]
    elif fault == "empty":
        assert not calls.deletes
    else:
        assert calls.deletes == [("collection", [41])] * (1 + calls.failures)
    assert len(requests) == int(fault == "retry" and mode == "enforce")
    assert len(generations) == int(action == "modified" and not requests)


def test_staged_retry_leaves_old_generation_deletions_deferred(vector_update, update) -> None:
    ctx, dispatcher, requests, generations = update
    ctx = replace(ctx, staging=True)
    store = ctx.sqlite_store
    path, _, calls = vector_update
    sem = dispatcher._get_semantic_indexer(ctx)
    sem.collection = "staged"
    sem.embedding_dimension = 3
    sem.distance_metric = "cosine"

    def prepare() -> None:
        ctx.registry_entry.index_generation = "g2"

    sem._prepare_for_writes = prepare
    path.write_text("def price(x): return x + 1\n")
    for expected in [(1, 0, 0), (0, 1, 0), (0, 0, 1)]:
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([FileChange(path.name, "modified")])
        assert (stats.errors, stats.files_indexed, stats.files_skipped) == expected
        assert len(store.get_pending_vector_deletions()) == 1
        assert indexer._closeout_marker(path.name).is_dir() == bool(stats.errors)
    assert not calls.deletes and calls.batches == [[path]]
    assert not requests and len(generations) == 1


def test_deletion_only_retry_requires_current_store(vector_update, update) -> None:
    from mcp_server.storage.store_registry import StoreRegistry

    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, _, calls = vector_update
    calls.failures = 1
    path.write_text("def price(x): return x + 1\n")
    ctx.registry_entry.index_path = store.db_path
    current = StoreRegistry.binding(ctx.registry_entry)
    for binding, expected in [(current, 1), (("stale",), 1), (current, 0)]:
        store.registry_binding = binding
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([FileChange(path.name, "modified")])
        assert (stats.errors, stats.files_indexed) == (expected, 1 - expected)
        assert indexer._closeout_marker(path.name).is_dir() == bool(expected)
        assert len(store.get_pending_vector_deletions()) == expected
        assert len(calls.deletes) == 2 - expected
    assert calls.batches == [[path]] and len(requests) == 1 and not generations


def test_retry_drains_only_the_current_collection(vector_update, update) -> None:
    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, old, calls = vector_update
    with store._get_connection() as conn:
        store._record_pending_vector_deletions(
            conn, [dict(profile_id="fixture", chunk_id=old, point_id=41, collection="previous")]
        )
    calls.failures = 1
    path.write_text("def price(x): return x + 1\n")
    for errors in (1, 0):
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([FileChange(path.name, "modified")])
        assert (stats.errors, stats.files_indexed) == (errors, 1 - errors)
        assert store.has_pending_vector_deletions("collection") == bool(errors)
        assert store.has_pending_vector_deletions("previous")
    assert calls.deletes == [("collection", [41]), ("collection", [41])]
    assert calls.batches == [[path]]
    assert len(requests) == 1 and not generations


@pytest.mark.parametrize("failures", [0, 1])
def test_generation_change_during_delete_keeps_ledger(vector_update, update, failures: int) -> None:
    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, _, calls = vector_update
    calls.failures = failures
    path.write_text("def price(x): return x + 1\n")
    calls.switch = True
    for expected in [1] * (failures + 1) + [0]:
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([FileChange(path.name, "modified")])
        assert (stats.errors, stats.files_indexed) == (expected, 1 - expected)
        assert len(store.get_pending_vector_deletions()) == expected
        assert indexer._closeout_marker(path.name).is_dir() == bool(expected)
    # The first generation's completed batch cannot attest to the replacement.
    assert calls.batches == [[path], [path]]
    assert calls.deletes == [("collection", [41])] * (failures + 2)
    assert len(requests) == 1 and not generations


def test_initial_delete_uses_generation_before_dispatch(vector_update, update, monkeypatch) -> None:
    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, _, calls = vector_update
    path.write_text("def price(x): return x + 1\n")
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    index_file = dispatcher.index_file

    def switched(*args, **kwargs):
        ctx.registry_entry.index_generation = "g2"
        return index_file(*args, **kwargs)

    monkeypatch.setattr(dispatcher, "index_file", switched)
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    assert indexer._index_file(path.name) == "error"
    assert not calls.deletes and len(store.get_pending_vector_deletions()) == 1
    assert not list(indexer._closeout_marker(path.name).iterdir())
    assert indexer._index_file(path.name) == "indexed"
    assert indexer._index_file(path.name) == "skipped"
    assert calls.deletes == [("collection", [41])]
    assert not requests and len(generations) == 1


def test_legacy_move_still_rebuilds_destination(update, monkeypatch) -> None:
    ctx, dispatcher, _, _ = update
    target = ctx.workspace_root / "renamed.py"
    target.write_text("def price(x): return x+1\n")
    rebuilt = []
    monkeypatch.setattr(dispatcher, "move_file", lambda *args: None)
    monkeypatch.setattr(
        dispatcher, "rebuild_semantic_for_paths", lambda ctx, paths: rebuilt.extend(paths)
    )
    indexer = IncrementalIndexer(ctx.sqlite_store, dispatcher, ctx.workspace_root, ctx=ctx)
    stats = indexer.update_from_changes([FileChange(target.name, "renamed", "price.py")])
    assert (stats.errors, stats.files_moved) == (0, 1)
    assert rebuilt == [target]


@pytest.mark.parametrize("action", ["renamed", "deleted"])
@pytest.mark.parametrize(("failures", "switch"), [(0, False), (2, False), (0, True)])
def test_vector_cleanup_after_path_change(
    vector_update, update, action: str, failures: int, switch: bool
) -> None:
    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, old, calls = vector_update
    before = store.get_chunk_summary(old)
    calls.failures = failures
    calls.switch = switch
    blocked = failures + int(switch)
    if action == "renamed":
        target = path.rename(path.with_name("renamed.py"))
        change = FileChange(target.name, action, path.name)
    else:
        path.unlink()
        change = FileChange(path.name, action)
    for attempt in range(blocked + 2):
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([change])
        assert stats.errors == (attempt < blocked)
        assert stats.files_moved == (action == "renamed" and attempt >= blocked)
        assert stats.files_removed == (action == "deleted" and attempt >= blocked)
        assert indexer._closeout_marker(change.path).is_dir() == (attempt < blocked)
        assert len(store.get_pending_vector_deletions()) == int(attempt < blocked)
        if action == "renamed":
            assert store.get_chunk_summary(old) == before
            assert store.get_semantic_point_ids("fixture", [old]) == [42]
        else:
            assert not store.get_chunk_summary(old) and not store.get_symbol("price")
    assert calls.deletes == [("collection", [41])] * (blocked + 1)
    assert calls.batches == ([[target]] * (1 + int(switch)) if action == "renamed" else [])
    assert not requests and not generations


@pytest.mark.parametrize("vector_update", [b"\n", b"\r\n"], indirect=True, ids=["lf", "crlf"])
@pytest.mark.parametrize("fault", ["fence", "exception", "deletion", "clean"])
def test_rename_replay_after_sqlite_move(vector_update, update, monkeypatch, fault: str) -> None:
    from mcp_server.setup import semantic_preflight

    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path, old, calls = vector_update
    before = store.get_chunk_summary(old)
    target = path.rename(path.with_name("renamed.py"))
    change = FileChange(target.name, "renamed", path.name)
    original = semantic_preflight.run_semantic_preflight
    preflights = []
    calls.failures = int(fault == "deletion")

    def preflight(**kwargs) -> SimpleNamespace:
        preflights.append(1)
        if fault == "exception" and len(preflights) == 1:
            raise RuntimeError("Preflight unavailable")
        if fault == "fence" and len(preflights) == 1:
            ctx.registry_entry.index_generation = "g2"
        return original(**kwargs)

    monkeypatch.setattr(semantic_preflight, "run_semantic_preflight", preflight)
    for attempt in range(3):
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([change])
        blocked = fault != "clean" and attempt == 0
        assert (stats.errors, stats.files_moved) == (blocked, not blocked)
        assert indexer._closeout_marker(target.name).is_dir() == blocked
        assert store.get_chunk_summary(old) == before
        assert not store.get_file_by_path(path.name) and store.get_file_by_path(target.name)
        if not blocked:
            assert store.get_semantic_point_ids("fixture", [old]) == [42]
            assert not store.get_pending_vector_deletions()
    assert len(preflights) == 1 + int(fault in ("fence", "exception"))
    assert calls.batches == [[target]]
    assert calls.deletes == [("collection", [41])] * (calls.failures + 1)
    assert not requests and not generations
    with closing(sqlite3.connect(store.db_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM file_moves").fetchone() == (1,)
    # A coincidentally matching destination is not proof of a different move.
    other = FileChange(target.name, "renamed", "other.py")
    assert indexer.update_from_changes([other]).errors == 1


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    "fault", ["clean", "preflight", "content", "profile", "generation", "late_generation"]
)
def test_live_strict_rename_preserves_sqlite_chunks(
    update, monkeypatch, newline: bytes, fault: str
) -> None:
    from chunker.core import chunk_file

    from mcp_server.setup import semantic_preflight
    from mcp_server.utils.semantic_indexer import SemanticIndexer

    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    source = ctx.workspace_root / "price.py"
    content = b"def price(x): return x+1" + newline
    source.write_bytes(content)
    build_shard = dispatcher._build_exact_bounded_python_shard

    def chunks(path: Path) -> list:
        return chunk_file(path, "python", extract_metadata=True, include_retrieval_metadata=True)

    def shard(path: Path, text: str, root: Path) -> dict:
        return {**build_shard(path, text, root), "chunks": [c.__dict__ for c in chunks(path)]}

    monkeypatch.setattr(dispatcher, "_build_exact_bounded_python_shard", shard)
    assert not dispatcher.index_file(ctx, source).error
    old = chunks(source)[0].chunk_id
    prior = store.get_file_by_path(source)
    summary = store.get_chunk_summary(old)
    assert summary["is_authoritative"]
    generations.clear()
    target = source.rename(source.with_name("renamed.py"))
    assert chunks(target)[0].chunk_id != old

    sem = object.__new__(SemanticIndexer)
    sem._qdrant_available = True
    sem.path_resolver = store.path_resolver
    sem.sqlite_store = store
    sem.staging = False
    sem.semantic_profile = SimpleNamespace(profile_id="fixture")
    sem.collection = "active"
    sem._prepare_for_writes = lambda: None
    sem._invalidate_collection_provenance = lambda **kwargs: None
    embedded = []
    points = []
    batches = []
    preflight = semantic_preflight.run_semantic_preflight
    first = True

    def embed(texts: list[str], **kwargs) -> list[list[float]]:
        embedded.extend(texts)
        if first and fault == "late_generation":
            ctx.registry_entry.index_generation = "g2"
        return [[1.0] for _ in texts]

    def batch(paths: list[Path], **kwargs) -> dict:
        if first and fault == "content":
            target.write_bytes(b"def edited(x): return x-1" + newline)
        if first and fault == "generation":
            ctx.registry_entry.index_generation = "g2"
        if first and fault == "profile":
            with closing(sqlite3.connect(store.db_path)) as db, db:
                db.execute(
                    "UPDATE chunk_summaries SET profile_id='other' WHERE chunk_hash=?", (old,)
                )
        stats = SemanticIndexer.index_files_batch(sem, paths, **kwargs)
        batches.append(stats)
        return stats

    @contextmanager
    def lease(repo_id: str, *, ctx) -> Iterator[SemanticIndexer]:
        yield sem

    monkeypatch.setattr(sem, "_embed_texts", embed)
    monkeypatch.setattr(sem, "_upsert_points_batched", lambda path, values: points.extend(values))
    monkeypatch.setattr(sem, "index_files_batch", batch)
    monkeypatch.setattr(dispatcher, "_match_plugin", lambda *args: None)
    monkeypatch.delattr(dispatcher, "_get_semantic_indexer")
    monkeypatch.setattr(dispatcher, "_semantic_enabled", True)
    monkeypatch.setattr(
        dispatcher, "_semantic_registry", SimpleNamespace(lease=lease, _resolve=lambda *args: None)
    )
    monkeypatch.setattr(
        semantic_preflight,
        "run_semantic_preflight",
        lambda **kw: (
            SimpleNamespace(to_dict=lambda: {"can_write_semantic_vectors": False})
            if first and fault == "preflight"
            else preflight(**kw)
        ),
    )

    change = FileChange(target.name, "renamed", source.name)
    for attempt in range(3):
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([change])
        blocked = attempt == 0 and fault != "clean"
        assert (stats.errors, stats.files_moved) == (blocked, not blocked)
        assert indexer._closeout_marker(target.name).is_dir() == blocked
        row = store.get_file_by_path(target)
        assert (row["id"], row["content_hash"]) == (prior["id"], prior["content_hash"])
        assert store.find_chunk_at_line(target.name, 1)["chunk_hash"] == old
        if blocked:
            assert not points
            assert bool(embedded) == (fault == "late_generation")
            if fault in ("content", "generation", "late_generation"):
                assert batches[-1]["files_failed"] == 1
            elif fault == "profile":
                assert batches[-1]["missing_summary_chunk_ids"] == [old]
                with closing(sqlite3.connect(store.db_path)) as db, db:
                    db.execute(
                        "UPDATE chunk_summaries SET profile_id=? WHERE chunk_hash=?",
                        (summary["profile_id"], old),
                    )
            target.write_bytes(content)
        assert store.get_chunk_summary(old) == summary
        first = False

    (chunk_point,) = [point for point in points if point.payload.get("source_chunk_id") == old]
    assert chunk_point.payload["file"] == str(target)
    assert all(point.payload["relative_path"] == target.name for point in points)
    assert summary["summary_text"] in chunk_point.payload["embedding_text"]
    assert store.get_semantic_point_ids("fixture", [old]) == [chunk_point.id]
    with closing(sqlite3.connect(store.db_path)) as db:
        assert db.execute(
            "SELECT collection FROM semantic_points WHERE profile_id=? AND chunk_id=?",
            ("fixture", old),
        ).fetchone() == ("active",)
    assert store.get_file_by_path(source) is None
    assert not requests and not generations and not sem.staging and not ctx.staging


@pytest.mark.parametrize(
    "owner_changes",
    [
        "before_batch",
        "embedding",
        "point_upsert",
        "remove_foreign",
        "remove_owner",
        "reassign_on_delete",
        "rename_owner",
        "claim_on_move",
        "refresh",
    ],
)
def test_live_strict_semantics_preserve_foreign_summary_and_points(
    update, monkeypatch, owner_changes: str
) -> None:
    from mcp_server.plugins.python_plugin.plugin import Plugin
    from mcp_server.utils.semantic_indexer import SemanticIndexer

    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    tax = ctx.workspace_root / "tax.py"
    vat = ctx.workspace_root / "vat.py"
    tax.write_text("from A import rate\ndef price(x): return x*rate\n")
    vat.write_text("from B import rate\ndef price(x): return x*rate\n")
    plugin = Plugin(preindex=False)
    plugin.bind(ctx)
    monkeypatch.delattr(dispatcher, "_build_exact_bounded_python_shard")
    monkeypatch.setattr(dispatcher, "_match_plugin", lambda *args: plugin)

    sem = object.__new__(SemanticIndexer)
    sem._qdrant_available = True
    sem.sqlite_store = store
    sem.path_resolver = store.path_resolver
    sem.staging = False
    sem.semantic_profile = SimpleNamespace(profile_id="fixture")
    sem.collection = "active"
    sem._prepare_for_writes = lambda: None
    sem._invalidate_collection_provenance = lambda **kwargs: None
    embedded = []
    upserted = []
    active = {}
    deleted = []
    racing = False

    def transfer_summary(file_id: int) -> None:
        with closing(sqlite3.connect(store.db_path)) as db, db:
            db.execute("UPDATE chunk_summaries SET file_id=? WHERE chunk_hash=?", (file_id, chunk))

    def embed(texts: list[str], **kwargs) -> list[list[float]]:
        embedded.extend(texts)
        if racing and owner_changes == "embedding":
            transfer_summary(tax_id)
        return [[1.0] for _ in texts]

    def upsert(path: Path, points: list) -> None:
        upserted.extend(points)
        active.update((point.id, point.payload) for point in points)
        if racing and owner_changes == "point_upsert":
            transfer_summary(tax_id)

    sem._embed_texts = embed
    sem._upsert_points_batched = upsert

    def delete_points(ids: list, collection: str) -> int:
        assert collection == sem.collection
        deleted.extend(ids)
        for point_id in ids:
            active.pop(point_id, None)
        return len(ids)

    sem.delete_remote_points = delete_points

    @contextmanager
    def lease(repo_id: str, *, ctx) -> Iterator[SemanticIndexer]:
        yield sem

    monkeypatch.delattr(dispatcher, "_get_semantic_indexer")
    monkeypatch.setattr(dispatcher, "_semantic_enabled", True)
    monkeypatch.setattr(
        dispatcher, "_semantic_registry", SimpleNamespace(lease=lease, _resolve=lambda *args: None)
    )

    if owner_changes == "claim_on_move":
        with monkeypatch.context() as lexical:
            lexical.setattr(dispatcher, "_semantic_enabled", False)
            assert not dispatcher.index_file(ctx, tax).error
            assert not dispatcher.index_file(ctx, vat).error
        chunk = store.find_chunk_at_line(vat.name, 2)["chunk_hash"]
        assert store.find_chunk_at_line(tax.name, 2)["chunk_hash"] == chunk
        move = store.move_file
        claimed = []

        def move_then_claim(*args, **kwargs) -> bool:
            moved = move(*args, **kwargs)
            assert dispatcher.rebuild_semantic_for_paths(ctx, [vat])["semantic_indexed"] == 1
            claimed.extend(store.get_semantic_point_ids("fixture", [chunk]))
            return moved

        monkeypatch.setattr(store, "move_file", move_then_claim)
        target = tax.rename(tax.with_name("moved.py"))
        assert dispatcher.move_file(ctx, tax, target).status == IndexResultStatus.ERROR
        assert store.get_chunk_summary(chunk)["file_id"] == store.get_file_by_path(vat)["id"]
        assert len(claimed) == 1 and store.get_semantic_point_ids("fixture", [chunk]) == claimed
        assert active[claimed[0]]["file"] == str(vat)
        assert not store.get_pending_vector_deletions() and not deleted
        return

    assert not dispatcher.index_file(ctx, tax).error
    tax_id = store.get_file_by_path(tax)["id"]
    chunk = store.find_chunk_at_line(tax.name, 2)["chunk_hash"]
    summary = store.get_chunk_summary(chunk)
    assert summary["is_authoritative"] and summary["file_id"] == tax_id
    links = store.get_semantic_point_ids("fixture", [chunk])
    assert len(links) == 1
    tax_points = dict(active)
    assert all(payload["file"] == str(tax) for payload in tax_points.values())
    assert summary["summary_text"] in tax_points[links[0]]["embedding_text"]
    embedded.clear()
    upserted.clear()
    requests.clear()
    generations.clear()

    if owner_changes == "refresh":
        from mcp_server.indexing.summarization import FileBatchSummarizer

        monkeypatch.setattr(
            FileBatchSummarizer, "_prompt_fingerprint", lambda self: "new-fingerprint"
        )
    during_batch = owner_changes in ("embedding", "point_upsert")
    if not during_batch:
        result = dispatcher.index_file(ctx, vat)
        assert result.status == IndexResultStatus.ERROR
        if owner_changes == "refresh":
            assert result.semantic["semantic_stage"] == "blocked_summary_ownership"
    else:
        with monkeypatch.context() as lexical:
            lexical.setattr(dispatcher, "_semantic_enabled", False)
            assert not dispatcher.index_file(ctx, vat).error
        transfer_summary(store.get_file_by_path(vat)["id"])
        racing = True
        result = dispatcher.rebuild_semantic_for_paths(ctx, [vat])
        assert result["semantic_failed"] == 1 and result["semantic_indexed"] == 0

    assert store.get_file_by_path(vat)["id"] != tax_id
    assert store.find_chunk_at_line(vat.name, 2)["chunk_hash"] == chunk
    assert store.find_chunk_at_line(tax.name, 2)["chunk_hash"] == chunk
    assert store.get_chunk_summary(chunk) == summary
    assert store.get_semantic_point_ids("fixture", [chunk]) == links
    assert all(active[point_id] == payload for point_id, payload in tax_points.items())
    assert not deleted and not requests and not generations
    assert bool(embedded) == during_batch
    assert bool(upserted) == (owner_changes == "point_upsert")
    assert all(point.payload["file"] == str(vat) for point in upserted)
    assert {row["point_id"] for row in store.get_pending_vector_deletions()} == {
        point.id for point in upserted
    }
    assert not sem.staging and not ctx.staging

    if owner_changes in ("rename_owner", "reassign_on_delete"):
        indexer = IncrementalIndexer(
            store, dispatcher, ctx.workspace_root, semantic_indexer=sem, ctx=ctx
        )
        repo_id = store.get_file_by_path(tax)["repository_id"]
        monkeypatch.setattr(indexer, "_get_repository_id", lambda: repo_id)

    if owner_changes == "before_batch":
        for fingerprint in (None, summary["prompt_fingerprint"]):
            evidence = store.get_semantic_readiness_evidence(
                "fixture", collection="active", expected_prompt_fingerprint=fingerprint
            )
            assert evidence["total_chunks"] == 2
            assert evidence["summary_count"] == 1
            assert evidence["missing_summaries"] == evidence["missing_vectors"] == 1
    elif owner_changes == "rename_owner":
        target = tax.rename(tax.with_name("moved.py"))
        result = indexer.update_from_changes([FileChange(target.name, "renamed", tax.name)])
        assert (result.files_moved, result.errors) == (1, 0)
        assert store.get_chunk_summary(chunk) == summary
        new_links = store.get_semantic_point_ids("fixture", [chunk])
        assert len(new_links) == 1 and active[new_links[0]]["file"] == str(target)
    elif owner_changes == "reassign_on_delete":
        remove = store.remove_file

        def remove_then_rebuild(relative_path: str, repository_id: int) -> bool:
            removed = remove(relative_path, repository_id)
            assert dispatcher.rebuild_semantic_for_paths(ctx, [vat])["semantic_indexed"] == 1
            return removed

        monkeypatch.setattr(store, "remove_file", remove_then_rebuild)
        tax.unlink()
        result = indexer.update_from_changes([FileChange(tax.name, "deleted")])
        assert (result.files_removed, result.errors) == (1, 0)
        assert store.get_chunk_summary(chunk)["file_id"] == store.get_file_by_path(vat)["id"]
        new_links = store.get_semantic_point_ids("fixture", [chunk])
        assert len(new_links) == 1 and active[new_links[0]]["file"] == str(vat)
        assert set(deleted) == set(tax_points)
        assert not store.get_pending_vector_deletions()
    elif owner_changes == "remove_foreign":
        assert dispatcher.index_file(ctx, vat).status == IndexResultStatus.ERROR
        assert store.find_chunk_at_line(vat.name, 2)["chunk_hash"] == chunk
        assert store.get_semantic_point_ids("fixture", [chunk]) == links
        assert not store.get_pending_vector_deletions()
        assert dispatcher.remove_file(ctx, vat).status == IndexResultStatus.DELETED
        assert store.get_file_by_path(vat) is None
        assert store.get_chunk_summary(chunk) == summary
        assert store.get_semantic_point_ids("fixture", [chunk]) == links
        assert active == tax_points and not deleted
    elif owner_changes == "remove_owner":
        assert dispatcher.remove_file(ctx, tax).status == IndexResultStatus.DELETED
        assert store.get_file_by_path(tax) is None
        assert store.find_chunk_at_line(vat.name, 2)["chunk_hash"] == chunk
        assert store.get_chunk_summary(chunk) is None
        assert not store.get_semantic_point_ids("fixture", [chunk])
        assert set(deleted) == set(tax_points) and not active
    elif owner_changes == "refresh":
        result = dispatcher.rebuild_semantic_for_paths(ctx, [tax])
        assert result["semantic_indexed"] == 1
        assert result["summaries_written"] == 1 and generations == [[chunk]]
        updated = store.get_chunk_summary(chunk)
        assert updated["file_id"] == tax_id and updated["prompt_fingerprint"] == "new-fingerprint"


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("refresh", [False, True], ids=["same-prompt", "changed-prompt"])
@pytest.mark.parametrize("fault", ["clean", "legacy-path", "rollback"])
def test_live_strict_rename_with_shared_chunk(
    update, monkeypatch, newline: bytes, refresh: bool, fault: str
) -> None:
    from mcp_server.indexing.summarization import FileBatchSummarizer
    from mcp_server.plugins.python_plugin.plugin import Plugin
    from mcp_server.utils.semantic_indexer import SemanticIndexer

    ctx, dispatcher, _, generations = update
    store = ctx.sqlite_store
    tax = ctx.workspace_root / "tax.py"
    vat = ctx.workspace_root / "vat.py"
    tax.write_bytes(newline.join([b"from A import rate", b"def price(x): return x*rate", b""]))
    vat.write_bytes(newline.join([b"from B import rate", b"def price(x): return x*rate", b""]))
    plugin = Plugin(preindex=False)
    plugin.bind(ctx)
    monkeypatch.delattr(dispatcher, "_build_exact_bounded_python_shard")
    monkeypatch.setattr(dispatcher, "_match_plugin", lambda *args: plugin)

    sem = object.__new__(SemanticIndexer)
    sem._qdrant_available = True
    sem.sqlite_store = store
    sem.path_resolver = store.path_resolver
    sem.staging = False
    sem.semantic_profile = SimpleNamespace(profile_id="fixture")
    sem.collection = "active"
    sem._prepare_for_writes = lambda: None
    sem._invalidate_collection_provenance = lambda **kwargs: None
    sem._embed_texts = lambda texts, **kwargs: [[1.0] for _ in texts]
    active = {}
    sem._upsert_points_batched = lambda path, points: active.update(
        (point.id, point.payload) for point in points
    )

    def delete_points(ids: list, collection: str) -> int:
        assert collection == sem.collection
        for point_id in ids:
            active.pop(point_id, None)
        return len(ids)

    sem.delete_remote_points = delete_points

    @contextmanager
    def lease(repo_id: str, *, ctx) -> Iterator[SemanticIndexer]:
        yield sem

    monkeypatch.delattr(dispatcher, "_get_semantic_indexer")
    monkeypatch.setattr(dispatcher, "_semantic_enabled", True)
    monkeypatch.setattr(
        dispatcher, "_semantic_registry", SimpleNamespace(lease=lease, _resolve=lambda *args: None)
    )

    assert dispatcher.index_file(ctx, tax).status == IndexResultStatus.INDEXED
    prior = store.get_file_by_path(tax)
    chunk = store.find_chunk_at_line(tax.name, 2)["chunk_hash"]
    summary = store.get_chunk_summary(chunk)
    if refresh:
        monkeypatch.setattr(
            FileBatchSummarizer, "_prompt_fingerprint", lambda self: "new-fingerprint"
        )
    assert dispatcher.index_file(ctx, vat).status == IndexResultStatus.ERROR
    assert store.find_chunk_at_line(vat.name, 2)["chunk_hash"] == chunk
    assert store.get_chunk_summary(chunk) == summary
    generations.clear()
    target = tax.rename(tax.with_name("moved.py"))
    change = FileChange(target.name, "renamed", tax.name)

    def replay() -> tuple[IncrementalStats, bool]:
        indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = indexer.update_from_changes([change])
        return stats, indexer._pending_closeout(indexer._closeout_marker(target.name))

    def stored_path() -> str:
        with closing(sqlite3.connect(store.db_path)) as db:
            return db.execute("SELECT path FROM files WHERE id=?", (prior["id"],)).fetchone()[0]

    if fault == "legacy-path":
        with monkeypatch.context() as patch:
            patch.setattr(
                dispatcher,
                "rebuild_semantic_for_paths",
                lambda *args: {"semantic_blocked": 1},
            )
            stats, pending = replay()
        assert (stats.errors, stats.files_moved, pending) == (1, 0, True)
        assert store.get_chunk_summary(chunk) == (None if refresh else summary)
        with closing(sqlite3.connect(store.db_path)) as db, db:
            db.execute("UPDATE files SET path=relative_path WHERE id=?", (prior["id"],))
        foreign_repo = store.ensure_repository_row(ctx.workspace_root / "other")
        foreign_id = store.store_file(
            foreign_repo, relative_path=target.name, content_hash=prior["content_hash"]
        )
    elif fault == "rollback":

        def fail_cleanup(**kwargs) -> dict:
            raise RuntimeError("Transient semantic cleanup failure")

        with monkeypatch.context() as patch:
            patch.setattr(sem, "cleanup_stale_semantic_artifacts", fail_cleanup)
            stats, pending = replay()
        assert (stats.errors, stats.files_moved, pending) == (1, 0, False)
        assert stored_path() == str(tax)
        assert store.get_chunk_summary(chunk) == summary

    attempts = [replay(), replay()]
    assert [(s.errors, s.files_moved, pending) for s, pending in attempts] == [(0, 1, False)] * 2
    assert stored_path() == str(target)
    if fault == "legacy-path":
        with closing(sqlite3.connect(store.db_path)) as db:
            assert db.execute("SELECT path FROM files WHERE id=?", (foreign_id,)).fetchone() == (
                target.name,
            )
    assert store.get_file_by_path(tax, prior["repository_id"]) is None
    moved = store.get_file_by_path(target, prior["repository_id"])
    for key in ("id", "repository_id", "hash", "content_hash"):
        assert moved[key] == prior[key]
    assert store.find_chunk_at_line(target.name, 2)["chunk_hash"] == chunk
    updated = store.get_chunk_summary(chunk)
    assert updated["file_id"] == prior["id"] and updated["is_authoritative"]
    if refresh:
        assert updated["prompt_fingerprint"] == "new-fingerprint"
        assert len(generations) == 1
    else:
        assert updated == summary and not generations
    (point,) = store.get_semantic_point_ids("fixture", [chunk])
    assert active[point]["file"] == str(target)
    assert updated["summary_text"] in active[point]["embedding_text"]
    assert not store.get_pending_vector_deletions()


def test_summary_refresh_refuses_owner_changed_after_selection(offline, tmp_path) -> None:
    store, _, args, _, _ = offline
    file_id = args["file_id"]
    chunk = args["chunks"][0]["chunk_id"]
    original = dict(llm_model="fixture", is_authoritative=True, profile_id="fixture")
    assert store.store_chunk_summary(chunk, file_id, 1, 1, "original", **original)
    store.upsert_semantic_point("fixture", chunk, 42, "active")
    selected = store.get_chunk_summary(chunk)
    assert selected["file_id"] == file_id

    repo = store.ensure_repository_row(tmp_path)
    owner = store.store_file(repo, tmp_path / "other.py", "other.py")
    with closing(sqlite3.connect(store.db_path)) as db, db:
        db.execute("UPDATE chunk_summaries SET file_id=? WHERE chunk_hash=?", (owner, chunk))
    assert not store.store_chunk_summary(chunk, file_id, 1, 1, "refresh", **original)
    assert store.get_chunk_summary(chunk) == {**selected, "file_id": owner}
    assert store.get_semantic_point_ids("fixture", [chunk]) == [42]
    assert not store.get_pending_vector_deletions()


@pytest.mark.parametrize("edited_before_move", [False, True])
@pytest.mark.parametrize("vector_update", [b"\r\n"], indirect=True)
def test_changed_rename_fails_closed(vector_update, update, edited_before_move: bool) -> None:
    ctx, dispatcher, _, _ = update
    store = ctx.sqlite_store
    source, old, calls = vector_update
    target = source.rename(source.with_name("renamed.py"))
    change = FileChange(target.name, "renamed", source.name)
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    marker = indexer._closeout_marker(target.name)
    if not edited_before_move:
        calls.failures = 1
        assert indexer.update_from_changes([change]).errors == 1
        assert marker.is_dir()

    target.write_bytes(b"def edited(x): return x-1\r\n")
    stats = indexer.update_from_changes([change])
    assert (stats.errors, stats.files_moved) == (1, 0)
    assert bool(store.get_file_by_path(source.name)) == edited_before_move
    assert bool(store.get_file_by_path(target.name)) != edited_before_move
    assert marker.is_dir() != edited_before_move
    assert store.get_chunk_summary(old)["is_authoritative"]
    assert bool(store.get_pending_vector_deletions()) != edited_before_move
    assert calls.batches == ([] if edited_before_move else [[target]])
    assert calls.deletes == ([] if edited_before_move else [("collection", [41])])


@pytest.mark.parametrize("content", ["", " \t\n", " \t\r\n", "def price(x): return x+1\n"])
def test_retry_requires_live_batch_and_proven_empty_input(
    update, monkeypatch, content: str
) -> None:
    from mcp_server.setup import semantic_preflight
    from mcp_server.utils.semantic_indexer import SemanticIndexer

    ctx, dispatcher, _, _ = update
    store = ctx.sqlite_store
    path = ctx.workspace_root / "added.py"
    path.write_bytes(content.encode("utf-8"))
    original = semantic_preflight.run_semantic_preflight
    outage = True
    lease_available = True
    batches = []
    sem = object.__new__(SemanticIndexer)
    sem._qdrant_available = True
    sem.path_resolver = store.path_resolver
    sem.sqlite_store = store
    sem.staging = True

    def batch(paths: list[Path], **kwargs) -> dict:
        batches.extend(paths)
        if content.strip():
            # A skip alone is ambiguous, even with a live lease.
            return {"files_skipped": 1, "total_embedding_units": 0}
        return SemanticIndexer.index_files_batch(sem, paths, **kwargs)

    @contextmanager
    def lease(repo_id: str, *, ctx) -> Iterator[SemanticIndexer]:
        if not lease_available:
            raise RuntimeError("Lease unavailable")
        yield sem

    def preflight(**kwargs) -> SimpleNamespace:
        if outage:
            raise RuntimeError("Preflight unavailable")
        return original(**kwargs)

    monkeypatch.setattr(sem, "index_files_batch", batch)
    monkeypatch.setattr(semantic_preflight, "run_semantic_preflight", preflight)
    monkeypatch.delattr(dispatcher, "_get_semantic_indexer")
    monkeypatch.setattr(dispatcher, "_semantic_enabled", True)
    monkeypatch.setattr(
        dispatcher, "_semantic_registry", SimpleNamespace(lease=lease, _resolve=lambda *args: None)
    )
    change = FileChange(path.name, "added")
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    marker = indexer._closeout_marker(path.name)
    assert indexer.update_from_changes([change]).errors == 1
    lexical = store.get_file_by_path(path.name)
    assert lexical and marker.is_dir()

    outage = False
    lease_available = False
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    assert indexer.update_from_changes([change]).errors == 1
    assert marker.is_dir() and not batches

    lease_available = True
    stats = indexer.update_from_changes([change])
    assert batches == [path]
    assert store.get_file_by_path(path.name) == lexical
    if content.strip():
        assert (stats.errors, stats.files_indexed) == (1, 0)
        assert marker.is_dir()
    else:
        assert (stats.errors, stats.files_indexed) == (0, 1)
        assert not marker.exists()
        stats = indexer.update_from_changes([change])
        assert (stats.errors, stats.files_skipped) == (0, 1)
        assert batches == [path]


@pytest.mark.parametrize("phase", ["unchanged", "replace", "registration"])
@pytest.mark.parametrize("public", [False, True])
def test_cosmetic_closeout_and_retry(
    update, offline, monkeypatch, phase: str, public: bool
) -> None:
    ctx, dispatcher, requests, generations = update
    _, writer, *_ = offline
    store = ctx.sqlite_store
    path = ctx.workspace_root / "price.py"
    path.write_text("def price(x):\n    return x+1\n")
    assert not dispatcher.index_file(ctx, path).error
    generations.clear()
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    if not public:
        # Reproduce the original incremental fixture's numeric SQLite row ID.
        repo_id = store.ensure_repository_row(ctx.workspace_root)
        monkeypatch.setattr(indexer, "_get_repository_id", lambda: repo_id)

    predict = writer.decision_fixture.predict

    async def change_generation(state: str) -> dict:
        if phase == "replace":
            _replace_database(store.db_path)
        elif phase == "registration":
            ctx.registry_entry.index_generation = "g2"
        return await predict(state)

    writer.decision_fixture = replace(writer.decision_fixture, predict=change_generation)
    observed = []
    original = dispatcher.index_file

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        observed.append(result)
        return result

    monkeypatch.setattr(dispatcher, "index_file", observe)
    path.write_text("def price(x):\n    return x + 1\n")
    blocked = phase != "unchanged"
    if public:
        later = ctx.workspace_root / "later.py"
        later.write_text("def later(): return 2\n")
        changes = [FileChange(path.name, "modified")]
        if blocked:
            changes.append(FileChange(later.name, "modified"))
        stats = indexer.update_from_changes(changes)
        assert (stats.errors, stats.files_indexed, stats.files_skipped) == (blocked, not blocked, 0)
        assert not (ctx.workspace_root / ".reindex-state").exists()
        assert not store.get_symbol("later")
    else:
        first = indexer._index_file(path.name)

    (result,) = observed
    rows = _rows(store.db_path)
    assert len(rows) == result.semantic["summaries_committed"] == int(not blocked)
    assert len(requests) == 1 and not generations
    if blocked:
        assert result.status == IndexResultStatus.ERROR
        assert result.semantic["semantic_stage"] == "blocked_summary_generation"
    else:
        assert result.semantic["summary_work"]["reused_targets"] == 1
        assert json.loads(rows[0][1])["reuse"]["predecessor_digest"]

    def recall() -> tuple:
        return (
            store.search_bm25("price")[0]["relative_path"],
            store.get_symbol("price")[0]["line_start"],
        )

    assert recall() == (path.name, 1)
    if public:
        fresh = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
        stats = fresh.update_from_changes([FileChange(path.name, "modified")])
        assert (stats.errors, stats.files_indexed, stats.files_skipped) == (0, blocked, not blocked)
    else:
        repeat = indexer._index_file(path.name)
        assert (first, repeat) == (("error", "indexed") if blocked else ("indexed", "skipped"))

    assert recall() == (path.name, 1)
    assert len(observed) == 1
    assert len(_rows(store.db_path)) == 1 and _rows(store.db_path)[0][0]
    assert dispatcher._count_missing_summaries_for_paths(ctx, [path]) == 0
    fresh = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    assert fresh._index_file(path.name) == "skipped"
    assert len(requests) == 1 and len(generations) == int(blocked)


def test_stale_store_and_repeat_fence_preserve_committed_summary(update, monkeypatch) -> None:
    from mcp_server.setup import semantic_preflight
    from mcp_server.storage.store_registry import StoreRegistry

    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path = ctx.workspace_root / "price.py"
    path.write_text("def price(x): return x+1\n")
    assert not dispatcher.index_file(ctx, path).error
    generations.clear()
    ctx.registry_entry.index_path = store.db_path
    store.registry_binding = StoreRegistry.binding(ctx.registry_entry)
    path.write_text("def price(x): return x + 1\n")
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    preflight = semantic_preflight.run_semantic_preflight
    attempts = []

    def replace_after_commit(**kwargs):
        attempts.append(1)
        _replace_database(store.db_path, expected_rows=1)
        return preflight(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(semantic_preflight, "run_semantic_preflight", replace_after_commit)
        assert indexer._index_file(path.name) == "error"
        rows = _rows(store.db_path)
        assert rows[0][0] and json.loads(rows[0][1])["reuse"]
        # An old borrowed store cannot grant fresh authority.
        assert indexer._index_file(path.name) == "error"
        assert len(attempts) == 1
        store.registry_binding = StoreRegistry.binding(ctx.registry_entry)
        assert indexer._index_file(path.name) == "error"
        assert len(attempts) == 2

    store.registry_binding = StoreRegistry.binding(ctx.registry_entry)
    assert indexer._index_file(path.name) == "indexed"
    assert indexer._index_file(path.name) == "skipped"
    assert _rows(store.db_path) == rows
    assert len(requests) == 1 and not generations


@pytest.mark.parametrize("failure", ["create", "clear"])
def test_marker_io_failure_keeps_retry_eligible(update, offline, monkeypatch, failure: str) -> None:
    ctx, dispatcher, requests, generations = update
    _, writer, *_ = offline
    store = ctx.sqlite_store
    path = ctx.workspace_root / "price.py"
    path.write_text("def price(x): return x+1\n")
    assert not dispatcher.index_file(ctx, path).error
    generations.clear()
    path.write_text("def price(x): return x + 1\n")
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    marker = indexer._closeout_marker(path.name)
    predict = writer.decision_fixture.predict

    async def fence(state: str) -> dict:
        ctx.registry_entry.index_generation = "g2"
        return await predict(state)

    writer.decision_fixture = replace(writer.decision_fixture, predict=fence)
    mkdir = Path.mkdir

    def deny_marker(self: Path, *args, **kwargs) -> None:
        if self == marker:
            raise PermissionError
        mkdir(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "create":
            patch.setattr(Path, "mkdir", deny_marker)
        assert indexer._index_file(path.name) == "error"
    assert not _rows(store.db_path)
    fresh = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    if failure == "clear":
        foreign = marker / "keep"
        foreign.write_text("untouched")
        assert fresh._index_file(path.name) == "error"
        assert foreign.read_text() == "untouched"
        foreign.unlink()
    else:
        assert not marker.exists()
    assert fresh._index_file(path.name) == "indexed"
    assert not marker.exists()
    assert fresh._index_file(path.name) == "skipped"
    assert len(requests) == len(generations) == 1


@pytest.mark.parametrize("action", ["delete", "rename"])
def test_pending_marker_retired_with_path(update, monkeypatch, action: str) -> None:
    ctx, dispatcher, requests, generations = update
    monkeypatch.setattr(dispatcher, "_get_semantic_indexer", lambda ctx: None)
    monkeypatch.setattr(dispatcher, "_match_plugin", lambda *args: None)
    indexer = IncrementalIndexer(ctx.sqlite_store, dispatcher, ctx.workspace_root, ctx=ctx)
    path = ctx.workspace_root / "price.py"
    path.write_text("def price(x): return x+1\n")
    assert indexer._index_file(path.name) == "indexed"
    marker = indexer._closeout_marker(path.name)
    indexer._mark_closeout(marker)
    if action == "delete":
        path.unlink()
        assert indexer._remove_file(path.name)
    else:
        new_path = path.rename(path.with_name("renamed.py"))
        assert indexer._move_file(path.name, new_path.name)
    assert not marker.exists() and not requests and not generations


@pytest.mark.parametrize("has_repo", [True, False])
def test_lexical_skip_and_repository_scope(update, monkeypatch, has_repo: bool) -> None:
    ctx, dispatcher, requests, generations = update
    store = ctx.sqlite_store
    path = ctx.workspace_root / "price.py"
    path.write_text("def price(x): return x+1\n")
    other_root = ctx.workspace_root / "other"
    other_root.mkdir()
    other_path = other_root / path.name
    other_path.write_bytes(path.read_bytes())
    other_id = store.ensure_repository_row(other_root)
    other = store.store_file(other_id, path=other_path, relative_path=path.name, language="python")
    if has_repo:
        store.ensure_repository_row(ctx.workspace_root)
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    monkeypatch.setattr(dispatcher, "_get_semantic_indexer", lambda ctx: None)
    assert indexer._index_file(path.name) == "indexed"
    assert store.get_file_by_path(path.name, other_id)["id"] == other

    def forbid(*args, **kwargs):
        pytest.fail("Unchanged lexical file must not initiate provider work")

    monkeypatch.setattr(dispatcher, "_get_semantic_indexer", forbid)
    monkeypatch.setattr(dispatcher, "get_semantic_summary_contract", forbid)
    assert indexer._index_file(path.name) == "skipped"
    assert not _rows(store.db_path) and not requests and not generations
    assert not indexer._closeout_marker(path.name).exists()


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (IndexResultStatus.SKIPPED_UNCHANGED, None, "skipped"),
        (IndexResultStatus.SKIPPED_TOCTOU, None, "skipped"),
        (IndexResultStatus.ERROR, "No plugin for other.ext (unsupported_extension)", "skipped"),
        (IndexResultStatus.ERROR, "Path excluded by repository policy", "skipped"),
        (IndexResultStatus.ERROR, "No plugin for admitted.py", "error"),
        (IndexResultStatus.NOT_FOUND, "file not found", "error"),
    ],
)
def test_dispatcher_outcomes(update, monkeypatch, status, error, expected) -> None:
    from mcp_server.dispatcher.dispatcher_enhanced import IndexResult

    ctx, dispatcher, requests, generations = update
    path = ctx.workspace_root / "other.ext"
    path.write_text("example")
    indexer = IncrementalIndexer(ctx.sqlite_store, dispatcher, ctx.workspace_root, ctx=ctx)
    result = IndexResult(status, path, None, None, error)
    monkeypatch.setattr(dispatcher, "index_file", lambda *args: result)
    assert indexer._index_file(path.name) == expected
    assert not requests and not generations and not indexer._closeout_marker(path.name).exists()
