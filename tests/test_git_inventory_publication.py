"""Committed Git inventories and SQLite generation parity at manager admission."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.storage.git_index_manager import GitAwareIndexManager, RebuildShutdownRequested
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.storage.store_registry import StoreRegistry
from tests.test_v13_data_storage import _seed_retained, runtime  # noqa: F401


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=repo, timeout=10, text=True, stderr=subprocess.PIPE
    ).strip()


def _commit(repo: Path) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fixture")
    return _git(repo, "rev-parse", "HEAD")


def _baseline(repo: Path, manager: GitAwareIndexManager, repo_id: str) -> str:
    (repo / "pkg").mkdir()
    (repo / "pkg/café.py").write_text("def oldtoken():\n    return 1\n", encoding="utf-8")
    # Stay below the half-of-tree rebuild threshold even for two edits.
    for i in range(4):
        (repo / f"padding{i}.fixture").write_text("padding")
    commit = _commit(repo)
    result = manager.sync_repository_index(repo_id, force_full=True)
    assert result.action == "full_index", result.error
    return commit


def _rows(database: Path) -> dict[str, list[tuple]]:
    """Compare logical values independently of generated paths and integer IDs."""
    queries = {
        "files": "SELECT relative_path, content_hash FROM files WHERE is_deleted = 0",
        "symbols": "SELECT f.relative_path, s.name, s.kind, s.line_start, s.line_end "
        "FROM symbols s JOIN files f ON f.id = s.file_id",
        "chunks": "SELECT f.relative_path, c.chunk_id, c.content, c.line_start, c.line_end "
        "FROM code_chunks c JOIN files f ON f.id = c.file_id",
        "text": "SELECT f.relative_path, t.content FROM fts_code t JOIN files f ON f.id=t.file_id",
        "points": "SELECT profile_id, chunk_id, point_id, collection FROM semantic_points",
    }
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return {name: sorted(conn.execute(sql).fetchall()) for name, sql in queries.items()}


def _assert_fresh_parity(repo: Path, manager: GitAwareIndexManager, repo_id: str) -> None:
    clone = repo.parent / "fresh"
    _git(repo, "clone", "--quiet", "--local", str(repo), str(clone))
    fresh_id = manager.registry.register_repository(str(clone), artifact_enabled=False)
    assert fresh_id != repo_id
    result = manager.rebuild_repository_index(fresh_id)
    assert result.action == "full_index", result.error
    published = manager.registry.get(repo_id)
    assert published.last_indexed_commit == result.commit == _git(repo, "rev-parse", "HEAD")
    assert ReadinessClassifier.classify_registered(published).ready
    assert _rows(published.index_path) == _rows(manager.registry.get(fresh_id).index_path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX control characters in file names")
def test_quoted_edits_rename_and_delete_match_independent_build(runtime: tuple) -> None:
    repo, registry, repo_id, _, manager = runtime
    _baseline(repo, manager, repo_id)
    original = repo / "pkg/café.py"
    original.write_bytes(b"def newtoken():\r\n    return 2\r\n")
    extra = repo / "added\tfile.py"
    extra.write_text("def shortlived(): pass\n")
    _commit(repo)
    result = manager.sync_repository_index(repo_id)
    assert result.action == "incremental_update", result.error
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert store.search_code_fts("newtoken") and not store.search_code_fts("oldtoken")
    assert store.get_symbol("newtoken") and not store.get_symbol("oldtoken")
    assert store.get_symbol("shortlived")

    renamed = "renamed\ncafé.py"
    original.rename(repo / renamed)
    extra.unlink()
    _commit(repo)
    result = manager.sync_repository_index(repo_id)
    assert result.action == "incremental_update", result.error
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert not store.search_code_fts("shortlived") and not store.get_symbol("shortlived")
    assert {row[0] for row in _rows(registry.get(repo_id).index_path)["files"]} == {
        "hello.py",
        renamed,
    }
    _assert_fresh_parity(repo, manager, repo_id)


@pytest.mark.parametrize("policy", [".gitignore", "pkg/.gitignore", ".mcp-index-ignore"])
def test_policy_only_commits_exclude_and_restore_tracked_file(runtime: tuple, policy: str) -> None:
    repo, registry, repo_id, _, manager = runtime
    _baseline(repo, manager, repo_id)
    before = _rows(registry.get(repo_id).index_path)
    (repo / policy).write_text("café.py\n", encoding="utf-8")
    _commit(repo)
    excluded = manager.sync_repository_index(repo_id)
    assert excluded.action == "full_index", excluded.error
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert not store.search_code_fts("oldtoken") and not store.get_symbol("oldtoken")
    assert store.get_file_id_by_path("pkg/café.py") is None

    (repo / policy).unlink()
    _commit(repo)
    restored = manager.sync_repository_index(repo_id)
    assert restored.action == "full_index", restored.error
    assert _rows(registry.get(repo_id).index_path) == before
    assert manager._resolve_ctx(repo_id).sqlite_store.search_code_fts("oldtoken")


@pytest.mark.parametrize(
    "fault",
    [
        "missing_base",
        "truncated",
        "timeout",
        "shutdown",
        "omitted_edit",
        "omitted_add",
        "omitted_delete",
    ],
)
def test_inventory_failure_cannot_advance_old_rows(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    repo, registry, repo_id, _, manager = runtime
    base = _baseline(repo, manager, repo_id)
    previous = registry.get(repo_id)
    if fault == "omitted_add":
        (repo / "new.py").write_text("def newtoken(): pass\n")
    elif fault == "omitted_delete":
        (repo / "pkg/café.py").unlink()
    else:
        (repo / "pkg/café.py").write_text("def newtoken(): pass\n")
    head = _commit(repo)
    run = manager._run_git
    observations = []

    def inject(args: list[str], cwd: Path, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "--name-status" in args:
            observations.append(args)
            if fault == "missing_base":
                args = ["0" * 40 if arg == base else arg for arg in args]
            elif fault == "timeout":
                raise subprocess.TimeoutExpired(args, 10)
            elif fault == "shutdown":
                manager.request_shutdown()
                raise RebuildShutdownRequested()
            else:
                output = b"M\0truncated.py" if fault == "truncated" else b""
                kwargs["stdout"].write(output)
                return subprocess.CompletedProcess(args, 0)
        return run(args, cwd, **kwargs)

    monkeypatch.setattr(manager, "_run_git", inject)
    result = manager.sync_repository_index(repo_id)
    assert len(observations) == 1 and "-z" in observations[0]
    current = registry.get(repo_id)
    if fault == "shutdown" or fault.startswith("omitted"):
        assert result.action == "failed"
        assert current.index_generation == previous.index_generation
        assert current.last_indexed_commit == base
        assert not ReadinessClassifier.classify_registered(current).ready
        if fault == "shutdown":
            assert not result.failure_recorded and "shutdown" in result.error
        elif fault == "omitted_add":
            assert "lacks 1 admitted source" in result.error
        else:
            assert "content hashes" in result.error
        return
    assert result.action == "full_index", result.error
    assert current.last_indexed_commit == head
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert store.get_symbol("newtoken") and not store.get_symbol("oldtoken")
    assert store.search_code_fts("newtoken") and not store.search_code_fts("oldtoken")


@pytest.mark.parametrize(
    "scope, drift", [("hello.py", "commit"), ("pkg", "commit"), ("pkg", "branch")]
)
def test_scoped_repair_refuses_git_drift_before_fencing(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch, scope: str, drift: str
) -> None:
    repo, registry, repo_id, _, manager = runtime
    (repo / "unrelated.py").write_text("def untouchedold(): pass\n")
    base = _baseline(repo, manager, repo_id)
    manager.store_registry = StoreRegistry.for_registry(registry)
    resolver = RepoResolver(registry, manager.store_registry)
    resolver._index_manager = manager
    ctx = resolver.resolve_ready(repo)
    assert ctx is not None
    before = registry.get(repo_id)
    update = registry.update_git_state
    barrier = threading.Barrier(2, timeout=15)

    def pause_at_refresh(repository: str) -> dict:
        # The resolver has completed its last ready check under the writer lock.
        barrier.wait()
        barrier.wait()
        return update(repository)

    def git_writer() -> None:
        barrier.wait()
        if drift == "commit":
            (repo / "unrelated.py").write_text("def untouchednew(): pass\n")
            _commit(repo)
        else:
            _git(repo, "switch", "-qc", "other")
        barrier.wait()

    target = repo / scope
    operation = Mock(
        side_effect=lambda stage: (
            manager.dispatcher.index_file(stage, target)
            if target.is_file()
            else manager.dispatcher.index_directory(stage, target, recursive=True)
        )
    )
    begin = Mock(wraps=registry.begin_generation_mutation)
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as executor:
        patch.setattr(registry, "update_git_state", pause_at_refresh)
        patch.setattr(registry, "begin_generation_mutation", begin)
        writer = executor.submit(git_writer)
        with pytest.raises(RuntimeError, match="Staged mutation did not publish"):
            resolver.mutate(ctx, operation)
        writer.result()

    begin.assert_not_called()
    operation.assert_not_called()
    current = registry.get(repo_id)
    assert current.index_generation == before.index_generation
    assert current.last_indexed_commit == base and not current.staleness_reason
    assert not resolver.classify(repo).ready
    assert ctx.sqlite_store.search_code_fts("untouchedold")
    assert ctx.sqlite_store.get_symbol("untouchedold")
    if drift == "commit":
        synced = manager.sync_repository_index(repo_id)
        assert synced.action == "incremental_update", synced.error
        current = resolver.resolve_ready(repo)
        assert current is not None
        store = current.sqlite_store
        assert store.search_code_fts("untouchednew") and not store.search_code_fts("untouchedold")
        assert store.get_symbol("untouchednew") and not store.get_symbol("untouchedold")


def test_plugin_loss_drops_copied_rows_and_scoped_fts_cannot_restore_them(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, registry, repo_id, _, manager = runtime
    (repo / "guide.md").write_text("# Stable guide\n")
    _baseline(repo, manager, repo_id)
    before = _rows(registry.get(repo_id).index_path)
    store = manager._resolve_ctx(repo_id).sqlite_store
    store.upsert_semantic_point("fixture", "pkg/café.py:file-summary", 123, "old-code")
    admission = manager.dispatcher.index_admission_reason

    def without_python(repo_id: str, path: Path, *args: Any, **kwargs: Any) -> str | None:
        if path.suffix == ".py":
            return "plugin_disabled"
        return admission(repo_id, path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(manager.dispatcher, "index_admission_reason", without_python)
        rebuilt = manager.sync_repository_index(repo_id, force_full=True)
        assert rebuilt.action == "full_index", rebuilt.error
        _assert_fresh_parity(repo, manager, repo_id)
        store = manager._resolve_ctx(repo_id).sqlite_store
        assert store.get_file_id_by_path("pkg/café.py") is None
        assert not store.get_semantic_point_ids("fixture", ["pkg/café.py:file-summary"])
        assert any(p["point_id"] == 123 for p in store.get_pending_vector_deletions())
        resolver = RepoResolver(registry, manager.store_registry)
        resolver._index_manager = manager
        ctx = resolver.resolve_ready(repo)
        assert ctx is not None
        resolver.mutate(ctx, lambda stage: {"lexical_rows": stage.sqlite_store.rebuild_fts_code()})
        store = manager._resolve_ctx(repo_id).sqlite_store
        assert not store.search_code_fts("oldtoken") and not store.get_symbol("oldtoken")

    restored = manager.sync_repository_index(repo_id, force_full=True)
    assert restored.action == "full_index", restored.error
    assert _rows(registry.get(repo_id).index_path) == before


def test_imports_survive_grammar_deferral_incremental_and_scoped_repair(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_server.utils.grammar_cache import GrammarAvailability

    repo, registry, repo_id, original, manager = runtime
    file_id, _ = _seed_retained(original, repo)
    with original._get_connection() as conn:
        conn.execute("UPDATE files SET language='rust' WHERE id=?", (file_id,))
    (repo / "lib.rs").write_text("pub fn deferred() {}\n")
    monkeypatch.setattr(
        manager, "_grammar_availability", lambda: GrammarAvailability({"rust": ("rust",)})
    )
    _baseline(repo, manager, repo_id)
    (repo / "hello.py").write_text("def changed(): pass\n")
    _commit(repo)
    result = manager.sync_repository_index(repo_id)
    assert result.action == "incremental_update", result.error
    assert result.degraded_languages["rust"]["deferred_files"] == 1
    ctx = manager._resolve_ctx(repo_id)
    resolver = RepoResolver(registry, manager.store_registry)
    resolver._index_manager = manager
    resolver.mutate(ctx, lambda stage: manager.dispatcher.index_file(stage, repo / "hello.py"))
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert store.get_grammar_degradation()["languages"]["rust"]["deferred_files"] == 1
    assert store.get_file_id_by_path("lib.rs") is None
    assert store.get_chunk_summary("document:fixture")["summary_text"] == "retained summary"
    assert store.get_semantic_point_ids("fixture", ["document:fixture"]) == [101]
    assert store.search_chunks_by_source_metadata(source_type="history")
    assert store.search_code_fts("retained") and store.search_code_fts("changed")


def test_incremental_publication_removes_extra_and_orphan_fts_rows(runtime: tuple) -> None:
    repo, registry, repo_id, original, manager = runtime
    _seed_retained(original, repo)
    _baseline(repo, manager, repo_id)
    detached = manager._resolve_ctx(repo_id).sqlite_store
    with detached._get_connection() as conn:
        conn.executemany(
            "INSERT INTO fts_code(content, file_id) VALUES (?, ?)",
            [("obsolete", "hello.py"), ("remnant", "gone.py")],
        )
    previous = registry.get(repo_id)
    (repo / "pkg/café.py").write_text("def changed(): pass\n")
    head = _commit(repo)
    result = manager.sync_repository_index(repo_id)
    assert result.action == "incremental_update", result.error
    assert registry.get(repo_id).last_indexed_commit == head
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert store.search_code_fts("hello") and store.search_code_fts("changed")
    for term in ("obsolete", "remnant"):
        assert not store.search_code_fts(term)
    assert store.search_code_fts("retained")
    assert store.search_chunks_by_source_metadata(source_type="history")
    assert store.get_chunk_summary("document:fixture")["summary_text"] == "retained summary"
    with closing(SQLiteStore(str(previous.index_path))) as old:
        assert old.search_code_fts("obsolete") and old.search_code_fts("remnant")


def test_copied_hashes_cannot_stand_in_for_a_skipped_full_walk(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, registry, repo_id, _, manager = runtime
    _baseline(repo, manager, repo_id)
    before = registry.get(repo_id)
    monkeypatch.setattr(
        manager.dispatcher, "index_directory", lambda *a, **kw: {"indexed_files": 0}
    )
    result = manager.sync_repository_index(repo_id, force_full=True)
    assert result.action == "failed" and "every admitted source" in result.error
    assert registry.get(repo_id).index_generation == before.index_generation


def test_imported_chunks_cannot_hide_unexpected_source_rows(runtime: tuple) -> None:
    from mcp_server.storage.git_index_manager import StagedRebuildError

    repo, _, _, store, manager = runtime
    file_id, _ = _seed_retained(store, repo)
    assert manager._index_path_has_durable_rows(store, {})
    store.store_chunk(
        file_id=file_id,
        content="copied code",
        content_start=0,
        content_end=11,
        line_start=1,
        line_end=1,
        chunk_id="copied-code",
        node_id="copied-code",
        treesitter_file_id="fixture",
    )
    assert "imported-note.md" not in manager._removable_source_paths(store)
    with pytest.raises(StagedRebuildError, match="content hashes"):
        manager._index_path_has_durable_rows(store, {})


def test_disposable_stage_paths_never_enter_warm_cache(runtime, monkeypatch) -> None:
    repo, registry, repo_id, _, manager = runtime
    dispatcher = manager.dispatcher
    unrelated = {str(repo.parent / "other.py"): (1, 2, "other")}
    dispatcher._file_cache.update(unrelated)
    _baseline(repo, manager, repo_id)
    assert dispatcher._file_cache == unrelated
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    assert dispatcher._file_cache == unrelated
    with closing(SQLiteStore(str(registry.get(repo_id).index_path))) as store:
        ctx = SimpleNamespace(sqlite_store=store)
        with store._get_connection() as conn:
            rows = dict(
                conn.execute(
                    "SELECT language, COUNT(*) FROM files WHERE is_deleted=0 GROUP BY language"
                )
            )
        assert rows.get("python", 0) >= 1
        assert dispatcher.get_statistics(ctx) == {"total": sum(rows.values()), "by_language": rows}

    def abort(stage):
        if stage == "before_publish":
            raise RuntimeError("stop publishing")

    monkeypatch.setattr(manager, "_rebuild_checkpoint", abort)
    assert manager.sync_repository_index(repo_id, force_full=True).action == "failed"
    assert dispatcher._file_cache == unrelated


def test_project_bounded_policy_recomputes_on_enable_and_removal(runtime: tuple) -> None:
    repo, _, repo_id, _, manager = runtime
    _baseline(repo, manager, repo_id)
    policy = repo / ".mcp-index-bounded"
    policy.write_text("code-index-mcp-v1\n")
    for enabled in (True, False):
        if not enabled:
            policy.unlink()
        _commit(repo)
        result = manager.sync_repository_index(repo_id)
        assert result.action == "full_index", result.error
        assert manager._resolve_ctx(repo_id).sqlite_store.get_symbol("oldtoken")
