"""Offline incremental closeout against the dispatcher and real SQLite rows."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from mcp_server.dispatcher.dispatcher_enhanced import IndexResultStatus
from mcp_server.indexing.change_detector import FileChange
from mcp_server.indexing.incremental_indexer import IncrementalIndexer
from tests.test_summary_decisions import _replace_database, offline, update  # noqa: F401


def _rows(db_path: str) -> list[tuple]:
    with closing(sqlite3.connect(db_path)) as db:
        return db.execute("SELECT is_authoritative, audit_metadata FROM chunk_summaries").fetchall()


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
