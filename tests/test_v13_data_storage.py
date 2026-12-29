"""Retained-data and staged-publication regression controls."""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mcp_server.core.path_resolver import PathResolver
from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadinessState,
)
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import (
    LEGACY_CHUNK_ID_SCHEME,
    SnapshotStalledError,
    SQLiteStore,
    _SnapshotStallGuard,
    current_chunk_id_scheme,
)
from tests.test_git_index_manager import _get_head_commit, _make_git_repo
from tests.test_history_issue_storage import _history_record


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    repo = _make_git_repo(tmp_path)
    # Runtime databases must not become committed source during fixture edits.
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n")
    monkeypatch.setenv("MCP_INDEX_STORAGE_PATH", str(tmp_path / "indexes"))
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.chdir(tmp_path)
    registry = RepositoryRegistry(tmp_path / "registry.json")
    repo_id = registry.register_repository(str(repo))
    info = registry.get(repo_id)
    info.index_path.parent.mkdir(parents=True, exist_ok=True)
    store = SQLiteStore(str(info.index_path), path_resolver=PathResolver(repo))
    dispatcher = EnhancedDispatcher(
        plugins=[],
        enable_advanced_features=False,
        use_plugin_factory=False,
        semantic_search_enabled=False,
        memory_aware=False,
        multi_repo_enabled=False,
    )
    manager = GitAwareIndexManager(registry, dispatcher)
    try:
        yield repo, registry, repo_id, store, manager
    finally:
        dispatcher.shutdown()
        store.close()
        if manager.store_registry is not None:
            manager.store_registry.shutdown()


def _seed_retained(store, repo):
    repository_id = store.ensure_repository_row(repo, name="fixture")
    store.upsert_history_issue_documents(
        repository_id, [_history_record(91, "reflection", "2026-07-05T00:00:00Z")]
    )
    file_id = store.store_file(repository_id, repo / "imported-note.md", "imported-note.md")
    symbol_id = store.store_symbol(file_id, "RetainedDocument", "document", 1, 1)
    store.store_chunk(
        file_id=file_id,
        symbol_id=symbol_id,
        content="retained document sentinel",
        content_start=0,
        content_end=26,
        line_start=1,
        line_end=1,
        chunk_id="document:fixture",
        node_id="document:fixture",
        treesitter_file_id="imported",
        chunk_type="document",
    )
    store.store_reference(symbol_id, file_id, 1)
    store.store_chunk_summary(
        "document:fixture",
        file_id,
        0,
        26,
        "retained summary",
        llm_model="fixture",
        profile_id="fixture",
        is_authoritative=True,
    )
    store.upsert_semantic_point("fixture", "document:fixture", 101, "retained-collection")
    with store._get_connection() as connection:
        connection.execute(
            "INSERT INTO imports (file_id, imported_path, imported_name) VALUES (?, ?, ?)",
            (file_id, "retained-module", "RetainedDocument"),
        )
        store._record_pending_vector_deletions(
            connection,
            [
                {
                    "profile_id": "fixture",
                    "chunk_id": "old-code",
                    "point_id": 202,
                    "collection": "old-collection",
                }
            ],
        )
        connection.execute(
            "INSERT INTO file_moves (repository_id, old_relative_path, new_relative_path, "
            "content_hash, move_type) VALUES (?, 'before.md', 'imported-note.md', 'old', 'rename')",
            (repository_id,),
        )
        connection.execute(
            "INSERT INTO index_config (config_key, config_value) VALUES ('operator-fixture', 'keep')"
        )
    return file_id, symbol_id


def test_standalone_manager_reuses_generation_bound_store(runtime):
    _repo, _registry, repo_id, _store, manager = runtime
    first = manager._resolve_ctx(repo_id)
    second = manager._resolve_ctx(repo_id)
    assert manager.store_registry is not None
    assert first.sqlite_store is second.sqlite_store
    assert manager.store_registry.is_current(repo_id, first.sqlite_store)


def test_fixture_commits_do_not_capture_live_generation_files(runtime):
    repo, _registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    manager._resolve_ctx(repo_id)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    tracked_runtime = subprocess.check_output(
        ["git", "ls-files", ".mcp-index"], cwd=repo, text=True
    )
    assert not tracked_runtime
    subprocess.run(["git", "diff", "--cached", "--exit-code"], cwd=repo, check=True)


def test_production_rebuild_preserves_imported_data_links_and_cleanup_debt(runtime):
    repo, registry, repo_id, original, manager = runtime
    file_id, symbol_id = _seed_retained(original, repo)
    registry.update_indexed_commit(repo_id, _get_head_commit(repo), branch="main")
    original_path = Path(original.db_path)
    before = original_path.read_bytes()
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "full_index", result.error
    active = registry.get(repo_id)
    assert active.index_path != original_path
    assert original_path.read_bytes() == before
    rebuilt = SQLiteStore(str(active.index_path), path_resolver=PathResolver(repo))
    try:
        assert len(rebuilt.search_chunks_by_source_metadata(source_type="history")) == 1
        assert rebuilt.get_chunk_summary("document:fixture")["summary_text"] == "retained summary"
        assert rebuilt.get_semantic_point_ids("fixture", ["document:fixture"]) == [101]
        assert rebuilt.get_pending_vector_deletions()[0]["collection"] == "old-collection"
        assert rebuilt.search_code_fts("retained")
        assert rebuilt.search_code_fts("hello")
        with rebuilt._get_connection() as connection:
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
            assert (
                connection.execute(
                    "SELECT symbol_id FROM code_chunks WHERE chunk_id='document:fixture'"
                ).fetchone()[0]
                == symbol_id
            )
            assert (
                connection.execute(
                    "SELECT file_id FROM symbol_references WHERE symbol_id=?", (symbol_id,)
                ).fetchone()[0]
                == file_id
            )
            assert connection.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM file_moves").fetchone()[0] == 1
            assert (
                connection.execute(
                    "SELECT config_value FROM index_config WHERE config_key='operator-fixture'"
                ).fetchone()[0]
                == "keep"
            )
    finally:
        rebuilt.close()


def test_stage_has_early_fence_own_context_and_immutable_source(runtime, monkeypatch):
    repo, registry, repo_id, store, manager = runtime
    _seed_retained(store, repo)
    original = registry.get(repo_id)
    captured = _get_head_commit(repo)
    full_index = manager._full_index

    def inspect_stage(repo_id, ctx, **kwargs):
        assert registry.get(repo_id).staleness_reason == "index_publication_pending"
        assert ctx.staging is True
        assert ctx.registry_entry.index_generation != original.index_generation
        assert ctx.registry_entry.index_path == Path(ctx.sqlite_store.db_path)
        assert ctx.registry_entry.last_indexed_commit == captured
        assert ctx.workspace_root != repo
        assert (ctx.workspace_root / "hello.py").read_text() == "print('hello')\n"
        (repo / "hello.py").write_text("uncommitted private replacement\n")
        assert (ctx.workspace_root / "hello.py").read_text() == "print('hello')\n"
        return full_index(repo_id, ctx, **kwargs)

    monkeypatch.setattr(manager, "_full_index", inspect_stage)
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "failed"
    assert registry.get(repo_id).index_path == original.index_path
    assert registry.get(repo_id).staleness_reason == "partial_index_failure"


def test_repository_status_reports_published_generation_path(runtime):
    _repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    published = registry.get(repo_id).index_path
    assert published.exists()
    assert published.name != "current.db"
    status = manager.get_repository_status(repo_id)
    assert status["index_exists"] is True
    assert status["index_size_mb"] == published.stat().st_size / (1024 * 1024)


@pytest.mark.parametrize(
    "legacy_version,legacy_target", [(1, False), (3, False), (4, False), (3, True), (4, True)]
)
def test_registered_restore_upgrades_isolated_legacy_artifact(
    runtime, tmp_path, monkeypatch, legacy_version, legacy_target
):
    from importlib import resources

    repo, registry, repo_id, _store, manager = runtime
    if legacy_target:
        monkeypatch.setattr(
            "mcp_server.storage.sqlite_store.current_chunk_id_scheme",
            lambda: LEGACY_CHUNK_ID_SCHEME,
        )
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    published = registry.get(repo_id).index_path
    published_bytes = published.read_bytes()
    extracted = tmp_path / "legacy-artifact"
    extracted.mkdir()
    database = extracted / "current.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript(
            resources.files("mcp_server.storage")
            .joinpath("migrations/001_initial_schema.sql")
            .read_text(encoding="utf-8")
        )
        connection.execute(
            "INSERT INTO repositories(id, path, name) VALUES(1, ?, 'fixture')", (str(repo),)
        )
        file_id = connection.execute(
            "INSERT INTO files(repository_id, path, relative_path, language, "
            "size, hash, content_hash) VALUES(1, ?, 'hello.py', 'python', ?, ?, ?)",
            (
                str(repo / "hello.py"),
                (repo / "hello.py").stat().st_size,
                hashlib.sha256((repo / "hello.py").read_bytes()).hexdigest(),
                hashlib.sha256((repo / "hello.py").read_bytes()).hexdigest(),
            ),
        ).lastrowid
        if legacy_version >= 3:
            for version in range(2, legacy_version + 1):
                migration = resources.files("mcp_server.storage").joinpath(
                    f"migrations/{version:03d}_"
                    + {2: "relative_paths", 3: "stable_ids", 4: "semantic_points"}[version]
                    + ".sql"
                )
                statement = ""
                for line in migration.read_text(encoding="utf-8").splitlines(True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        try:
                            connection.execute(statement)
                        except sqlite3.OperationalError as exc:
                            if not str(exc).startswith("duplicate column name:"):
                                raise
                        statement = ""
            connection.execute(
                """INSERT INTO code_chunks
                   (file_id, content, content_start, content_end, line_start,
                    line_end, chunk_id, node_id, treesitter_file_id)
                   VALUES (?, ?, 0, ?, 1, 1, 'legacy-chunk', 'legacy-node', 'hello.py')""",
                (file_id, (repo / "hello.py").read_text(), (repo / "hello.py").stat().st_size),
            )
            if legacy_version == 4 and not legacy_target:
                connection.execute("""INSERT INTO semantic_points
                       (profile_id, chunk_id, point_id, collection)
                       VALUES ('legacy', 'legacy-chunk', 101, 'legacy-vectors')""")
        connection.commit()
    original = database.read_bytes()
    result = manager.restore_verified_artifact(
        repo_id, extracted, expected_commit=_get_head_commit(repo)
    )
    if (
        legacy_version >= 3
        and not legacy_target
        and current_chunk_id_scheme() != LEGACY_CHUNK_ID_SCHEME
    ):
        assert result.action == "failed"
        assert "ChunkSchemeMismatchError" in result.error
        assert database.read_bytes() == original
        assert registry.get(repo_id).index_path == published
        assert published.read_bytes() == published_bytes
        return
    assert result.action == "full_index", result.error
    assert database.read_bytes() == original
    with closing(sqlite3.connect(database)) as connection:
        assert (
            connection.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            == legacy_version
        )
    assert registry.get(repo_id).staleness_reason is None
    with manager._resolve_ctx(repo_id).sqlite_store._get_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
        if legacy_version >= 3:
            assert (
                connection.execute("SELECT content FROM code_chunks").fetchone()[0]
                == (repo / "hello.py").read_text()
            )


@pytest.mark.parametrize(
    "stage", ["stage_created", "before_replacement", "after_replacement", "before_provenance"]
)
def test_failed_generation_retains_old_bytes_and_pending_fence(runtime, monkeypatch, stage):
    repo, registry, repo_id, store, manager = runtime
    _seed_retained(store, repo)
    registry.update_indexed_commit(repo_id, _get_head_commit(repo), branch="main")
    original = registry.get(repo_id)
    before = original.index_path.read_bytes()

    def fail(point):
        if point == stage:
            raise OSError("private staging fault")

    monkeypatch.setattr(manager, "_rebuild_checkpoint", fail)
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "failed"
    assert "private" not in result.error
    current = RepositoryRegistry(registry.registry_path).get(repo_id)
    assert current.index_path == original.index_path
    assert original.index_path.read_bytes() == before
    assert current.staleness_reason == "partial_index_failure"


@pytest.mark.parametrize(
    "stage",
    [
        "stage_created",
        "before_replacement",
        "after_replacement",
        "before_provenance",
        "before_publish",
    ],
)
def test_shutdown_request_abandons_the_unpublished_generation(runtime, stage):
    """#116 review S1: an in-flight rebuild stops before it publishes once the
    owning service starts shutting down, instead of finishing a full rebuild
    the shutdown watchdog then cuts off."""
    repo, registry, repo_id, store, manager = runtime
    _seed_retained(store, repo)
    registry.update_indexed_commit(repo_id, _get_head_commit(repo), branch="main")
    original = registry.get(repo_id)
    before = original.index_path.read_bytes()
    checkpoint = manager._rebuild_checkpoint

    def shutdown_at(point):
        if point == stage:
            manager.request_shutdown()
        checkpoint(point)

    manager._rebuild_checkpoint = shutdown_at
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "failed"
    assert "RebuildShutdownRequested" in result.error
    current = RepositoryRegistry(registry.registry_path).get(repo_id)
    assert current.index_path == original.index_path
    assert current.index_generation == original.index_generation
    assert original.index_path.read_bytes() == before
    # A stop is no failure: the untouched index goes back into service.
    assert current.staleness_reason is None
    assert "RebuildShutdownRequested" in current.last_sync_error


@pytest.mark.parametrize("stop", ["request", "ctrl_c"])
def test_stopping_a_text_only_update_keeps_the_ready_index_in_service(runtime, stop):
    """With semantic search off, a stop during an update of a ready index used
    to refuse every search until the next full rebuild."""
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    before = registry.get(repo_id)
    (repo / "added.py").write_text("def added_later():\n    return 1\n")
    subprocess.run(["git", "add", "added.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Add a file"], cwd=repo, check=True)
    checkpoint = manager._rebuild_checkpoint

    def stop_before_publish(point):
        if point == "before_publish":
            if stop == "ctrl_c":
                raise KeyboardInterrupt
            manager.request_shutdown()
        checkpoint(point)

    manager._rebuild_checkpoint = stop_before_publish
    if stop == "ctrl_c":
        with pytest.raises(KeyboardInterrupt):
            manager.sync_repository_index(repo_id)
    else:
        assert "RebuildShutdownRequested" in manager.sync_repository_index(repo_id).error

    current = RepositoryRegistry(registry.registry_path).get(repo_id)
    assert current.index_generation == before.index_generation
    assert current.staleness_reason is None
    assert ReadinessClassifier.classify_registered(current).state is (
        RepositoryReadinessState.STALE_COMMIT
    )


def test_shutdown_during_the_walk_is_recorded_as_abandoned(runtime, monkeypatch):
    """#116 re-check NIT 2: a walk stopped by shutdown is a
    ``RebuildShutdownRequested``, not a generic "did not complete cleanly"."""
    from mcp_server.storage.git_index_manager import UpdateResult

    repo, registry, repo_id, store, manager = runtime
    _seed_retained(store, repo)
    registry.update_indexed_commit(repo_id, _get_head_commit(repo), branch="main")
    original = registry.get(repo_id)

    def walk_stopped_by_shutdown(*args, **kwargs):
        manager.request_shutdown()
        return UpdateResult(indexed=1, skipped=3)

    monkeypatch.setattr(manager, "_full_index", walk_stopped_by_shutdown)
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "failed"
    assert "RebuildShutdownRequested" in result.error
    assert "did not complete cleanly" not in result.error
    current = RepositoryRegistry(registry.registry_path).get(repo_id)
    assert current.index_generation == original.index_generation


def test_rebuild_held_in_flight_is_released_by_shutdown_not_by_time(runtime, monkeypatch, tmp_path):
    """Deterministic in-flight-at-shutdown: the writer parks on an event-like
    hold and only the shutdown request releases it (no fixture-size timing)."""
    import threading

    repo, registry, repo_id, store, manager = runtime
    _seed_retained(store, repo)
    original = registry.get(repo_id)
    hold = tmp_path / "rebuild.hold"
    hold.write_text("hold\n")
    monkeypatch.setenv("MCP_TEST_REBUILD_HOLD_STAGE", "stage_created")
    monkeypatch.setenv("MCP_TEST_REBUILD_HOLD_FILE", str(hold))
    results = []
    writer = threading.Thread(
        target=lambda: results.append(manager.rebuild_repository_index(repo_id)), daemon=True
    )
    writer.start()
    held = Path(f"{hold}.held")
    for _ in range(3000):
        if held.exists():
            break
        writer.join(0.01)
    assert held.exists(), "writer never parked at its checkpoint"
    assert writer.is_alive()
    pending = RepositoryRegistry(registry.registry_path).get(repo_id)
    assert pending.staleness_reason == "index_publication_pending"

    manager.request_shutdown()
    writer.join(30)
    assert not writer.is_alive()
    assert hold.exists(), "the hold file was never removed; shutdown released the writer"
    assert results[0].action == "failed"
    assert "RebuildShutdownRequested" in results[0].error
    current = RepositoryRegistry(registry.registry_path).get(repo_id)
    assert current.index_generation == original.index_generation
    assert current.staleness_reason == "partial_index_failure"


def test_rebuild_hold_seam_is_inert_without_its_hold_file(runtime, monkeypatch, tmp_path):
    repo, registry, repo_id, store, manager = runtime
    _seed_retained(store, repo)
    monkeypatch.setenv("MCP_TEST_REBUILD_HOLD_STAGE", "stage_created")
    monkeypatch.setenv("MCP_TEST_REBUILD_HOLD_FILE", str(tmp_path / "absent.hold"))
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "full_index", result.error
    assert not (tmp_path / "absent.hold.held").exists()


def test_full_index_walk_observes_the_shutdown_request(runtime, monkeypatch):
    repo, registry, repo_id, store, manager = runtime
    _seed_retained(store, repo)
    seen = {}
    original = manager.dispatcher.index_directory

    def index_directory(ctx, path, recursive=True, cancel_check=None, **kwargs):
        seen["cancel_check"] = cancel_check
        manager.request_shutdown()
        return original(ctx, path, recursive=recursive, cancel_check=cancel_check, **kwargs)

    monkeypatch.setattr(manager.dispatcher, "index_directory", index_directory)
    result = manager.rebuild_repository_index(repo_id)
    assert seen["cancel_check"] is not None and seen["cancel_check"]() is True
    assert result.action == "failed"
    assert RepositoryRegistry(registry.registry_path).get(repo_id).staleness_reason == (
        "partial_index_failure"
    )


def test_storing_identical_files_does_not_invent_a_rename(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    first, second = repo / "one.py", repo / "two.py"
    first.write_text("same = 1\n")
    second.write_text(first.read_text())
    store = SQLiteStore(str(tmp_path / "index.db"), path_resolver=PathResolver(repo))
    try:
        repo_id = store.ensure_repository_row(repo)
        one = store.store_file(repo_id, first, "one.py")
        two = store.store_file(repo_id, second, "two.py")
        assert one != two
        assert {row["relative_path"] for row in store.get_all_files()} == {"one.py", "two.py"}
        with store._get_connection() as connection:
            assert connection.execute("SELECT COUNT(*) FROM file_moves").fetchone()[0] == 0
    finally:
        store.close()


def test_semantic_close_failure_prevents_generation_publication(runtime, monkeypatch):
    repo, registry, repo_id, store, manager = runtime
    _seed_retained(store, repo)
    original = registry.get(repo_id)
    semantic_registry = MagicMock()
    semantic_registry.evict.side_effect = OSError("synthetic flush failure")
    monkeypatch.setattr(manager.dispatcher, "_semantic_registry", semantic_registry)
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "failed"
    assert registry.get(repo_id).index_path == original.index_path
    assert registry.get(repo_id).staleness_reason == "partial_index_failure"


def test_staged_fts_rebuild_reads_snapshot_and_retains_imported_documents(runtime, tmp_path):
    repo, _registry, _repo_id, original, _manager = runtime
    _seed_retained(original, repo)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "hello.py").write_text("committedsentinel = 1\n")
    repository_id = original.ensure_repository_row(repo)
    original.store_file(repository_id, repo / "hello.py", "hello.py")
    (repo / "hello.py").write_text("privatesentinel = 1\n")
    destination = tmp_path / "staged.db"
    SQLiteStore.snapshot_database(Path(original.db_path), destination)
    staged = SQLiteStore(str(destination), path_resolver=PathResolver(repo, source_root=snapshot))
    try:
        staged.rebuild_fts_code()
        assert staged.search_code_fts("committedsentinel")
        assert not staged.search_code_fts("privatesentinel")
        assert staged.search_code_fts("retained")
    finally:
        staged.close()


def test_staged_summary_scope_matches_snapshot_input(runtime, tmp_path):
    repo, registry, repo_id, _original, manager = runtime
    snapshot = tmp_path / "summary-source"
    snapshot.mkdir()
    source = snapshot / "hello.py"
    source.write_text("def hello():\n    return 1\n")
    store = SQLiteStore(
        str(tmp_path / "summary-stage.db"), path_resolver=PathResolver(repo, source_root=snapshot)
    )
    ctx = RepoContext(
        repo_id=repo_id,
        sqlite_store=store,
        workspace_root=snapshot,
        tracked_branch="main",
        registry_entry=registry.get(repo_id),
        staging=True,
    )
    try:
        manager.dispatcher._persist_index_shard(
            ctx,
            source,
            source.read_text(),
            "python",
            {
                "chunks": [{"chunk_id": "summary-scope", "content": source.read_text()}],
            },
        )
        assert manager.dispatcher._count_missing_summaries_for_paths(ctx, [source]) == 1
        file_id = store.get_file_by_path(source)["id"]
        chunk_id = store.get_chunks_for_file(file_id)[0]["chunk_id"]
        contract = manager.dispatcher.get_semantic_summary_contract(ctx)
        store.store_chunk_summary(
            chunk_id,
            file_id,
            1,
            1,
            "stale",
            llm_model="fixture",
            profile_id=contract["profile_id"],
            prompt_fingerprint="stale",
            is_authoritative=True,
        )
        assert manager.dispatcher._count_missing_summaries_for_paths(ctx, [source]) == 1
        store.store_chunk_summary(
            chunk_id,
            file_id,
            1,
            1,
            "current",
            llm_model="fixture",
            profile_id=contract["profile_id"],
            prompt_fingerprint=contract["prompt_fingerprint"],
            is_authoritative=True,
        )
        assert manager.dispatcher._count_missing_summaries_for_paths(ctx, [source]) == 0
        with store._get_connection() as connection:
            connection.execute(
                "UPDATE chunk_summaries SET is_authoritative = NULL WHERE chunk_hash = ?",
                (chunk_id,),
            )
        assert manager.dispatcher._count_missing_summaries_for_paths(ctx, [source]) == 1
        with store._get_connection() as connection:
            assert connection.execute("SELECT path FROM files").fetchone()[0] == str(source)
    finally:
        store.close()


def test_summary_contract_uses_resolved_default_profile(runtime, monkeypatch):
    repo, registry, repo_id, store, manager = runtime
    settings = MagicMock()
    settings.semantic_default_profile = "legacy-default"
    settings.get_semantic_default_profile.return_value = "fixture"
    settings.get_profile_summarization_config.return_value = {}
    monkeypatch.setattr(
        "mcp_server.dispatcher.dispatcher_enhanced.reload_settings", lambda: settings
    )
    ctx = RepoContext(repo_id, store, repo, "main", registry.get(repo_id))

    contract = manager.dispatcher.get_semantic_summary_contract(ctx)

    assert contract["profile_id"] == "fixture"
    settings.get_profile_summarization_config.assert_called_once_with("fixture")


def test_code_refresh_retains_document_rows_and_records_all_profile_vector_debt(runtime):
    repo, registry, repo_id, store, manager = runtime
    file_id, document_symbol = _seed_retained(store, repo)
    store.store_chunk(
        file_id=file_id,
        content="old code",
        content_start=0,
        content_end=8,
        line_start=1,
        line_end=1,
        chunk_id="old-code",
        node_id="old-code",
        treesitter_file_id="fixture",
    )
    store.store_chunk_summary("old-code", file_id, 0, 8, "old summary", "fixture")
    store.upsert_semantic_point("secondary", "old-code:part:0", 303, "secondary-old")
    ctx = RepoContext(
        repo_id=repo_id,
        sqlite_store=store,
        workspace_root=repo,
        tracked_branch="main",
        registry_entry=registry.get(repo_id),
    )
    path = repo / "imported-note.md"
    path.write_text("new code")
    manager.dispatcher._persist_index_shard(
        ctx,
        path,
        "new code",
        "markdown",
        {
            "chunks": [{"chunk_id": "new-code", "content": "new code"}],
        },
    )
    assert store.get_chunk_by_chunk_id("document:fixture")["symbol_id"] == document_symbol
    assert store.get_chunk_summary("document:fixture")["summary_text"] == "retained summary"
    assert store.get_chunk_summary("old-code") is None
    assert store.get_semantic_point_ids("fixture", ["document:fixture"]) == [101]
    assert store.get_semantic_point_ids("secondary", ["old-code:part:0"]) == []
    assert any(
        row["point_id"] == 303 and row["collection"] == "secondary-old"
        for row in store.get_pending_vector_deletions()
    )


def _build_semantic_fixture(runtime, monkeypatch):
    import json
    from types import SimpleNamespace

    from mcp_server.config.settings import Settings
    from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry
    from tests.test_embedding_provenance import _FakeProvenanceProvider, _openai_response, _profile

    repo, registry, repo_id, _store, manager = runtime
    (repo / "hello.py").write_text(
        "def hello():\n    # TODO: maintain synthetic observation\n    return 'semantic sentinel'\n"
    )
    (repo / "same.py").write_text((repo / "hello.py").read_text())
    subprocess.run(["git", "add", "hello.py", "same.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Synthetic semantic fixture"], cwd=repo, check=True)
    monkeypatch.delenv("QDRANT_URL", raising=False)
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "true")
    # Building the profile caches settings from this environment, so save the old ones first.
    monkeypatch.setattr("mcp_server.config.settings._settings", None)
    # Like a written configuration: loading it gives every profile its own creation time.
    profile = _profile().to_dict()
    del profile["build_metadata"]["created_at"]
    settings = Settings(
        semantic_search_enabled=True,
        semantic_default_profile="fixture",
        semantic_profiles_json=json.dumps({"fixture": profile}),
    )
    # Code under test can cache settings from this environment. Restore the cache afterwards.
    monkeypatch.setattr("mcp_server.config.settings._settings", None)
    monkeypatch.setattr("mcp_server.config.settings.get_settings", lambda: settings)
    monkeypatch.setattr("mcp_server.utils.semantic_indexer_registry.get_settings", lambda: settings)
    monkeypatch.setattr(
        "mcp_server.dispatcher.dispatcher_enhanced.reload_settings", lambda: settings
    )
    provider = _FakeProvenanceProvider(_openai_response)
    monkeypatch.setattr(
        "mcp_server.utils.semantic_indexer.create_embedding_provider", lambda **kw: provider
    )
    global_probe = MagicMock(side_effect=AssertionError("Unowned global backend probe"))
    monkeypatch.setattr("mcp_server.setup.semantic_preflight.run_semantic_preflight", global_probe)

    class FixtureWriter:
        def __init__(self, db_path, **kwargs):
            self.db_path = db_path

        def _prompt_fingerprint(self):
            return "fixture-prompt"

        async def process_scope(self, **kwargs):
            store = SQLiteStore(self.db_path)
            try:
                rows = store.get_missing_summaries(limit=kwargs["limit"])
                for row in rows:
                    store.store_chunk_summary(
                        row["chunk_id"],
                        row["file_id"],
                        row["content_start"],
                        row["content_end"],
                        "Synthetic summary",
                        "fixture",
                        profile_id="fixture",
                        prompt_fingerprint=self._prompt_fingerprint(),
                        is_authoritative=True,
                    )
                return SimpleNamespace(
                    summaries_written=len(rows),
                    chunks_attempted=len(rows),
                    authoritative_chunks=len(rows),
                    missing_chunk_ids=[],
                    files_attempted=1,
                    files_summarized=1,
                )
            finally:
                store.close()

    monkeypatch.setattr("mcp_server.indexing.summarization.ComprehensiveChunkWriter", FixtureWriter)
    manager.dispatcher._semantic_enabled = True
    manager.dispatcher._semantic_registry = SemanticIndexerRegistry(registry)
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "full_index", (result.error, result.semantic)
    global_probe.assert_not_called()
    assert provider.calls
    ctx = manager._resolve_ctx(repo_id)
    from mcp_server.health.repository_readiness import ReadinessClassifier

    semantic_readiness = ReadinessClassifier.classify_semantic_registered(
        ctx.registry_entry, ctx.sqlite_store
    )
    assert semantic_readiness.ready, semantic_readiness.to_dict()

    return ctx, settings


@pytest.mark.parametrize("warm", [False, True], ids=["copy-first", "reader-first"])
def test_retained_copy_and_reader_share_published_owner(runtime, monkeypatch, warm):
    import asyncio
    import json

    from mcp_server.cli.tool_handlers import handle_search_code
    from mcp_server.core.repo_resolver import RepoResolver

    repo, registry, repo_id, _, manager = runtime
    # Deleting one hit must stay below the full-rebuild threshold.
    for name in ("one.opaque", "two.opaque"):
        (repo / name).write_bytes(b"\0")
        subprocess.run(["git", "add", name], cwd=repo, check=True)
    published, _ = _build_semantic_fixture(runtime, monkeypatch)
    owners = manager.dispatcher._semantic_registry
    resolver = RepoResolver(registry, manager.store_registry)
    owners.evict(repo_id)

    def search():
        blocks = asyncio.run(
            handle_search_code(
                arguments={"query": "concept", "repository": str(repo), "semantic": True},
                dispatcher=manager.dispatcher,
                repo_resolver=resolver,
            )
        )
        return json.loads(blocks[0].text)

    if warm:
        assert len(search()["results"]) == 2

    previous = _get_head_commit(repo)
    (repo / "same.py").unlink()
    subprocess.run(["git", "commit", "-qam", "remove one semantic hit"], cwd=repo, check=True)
    current = _get_head_commit(repo)
    observed = []
    copy = manager._copy_retained_vectors

    def copy_and_read(key, stage):
        with stage.sqlite_store._get_connection() as db:
            assert db.execute("SELECT count(*) FROM semantic_points").fetchone()[0] > 0
        copy(key, stage)
        observed.append(search())

    monkeypatch.setattr(manager, "_copy_retained_vectors", copy_and_read)
    result = manager.sync_repository_index(repo_id)
    assert len(observed) == 1, result
    payload = observed[0]
    assert len(payload.get("results", [])) == 2, payload
    assert payload["readiness"]["state"] == "stale_commit"
    assert payload["readiness"]["last_indexed_commit"] == previous
    assert payload["readiness"]["current_commit"] == current
    assert result.action == "incremental_update", result
    assert not resolver.is_current(published)
    hits = search()["results"]
    assert len(hits) == 1 and Path(hits[0]["file"]).name == "hello.py"


@pytest.mark.parametrize(
    "restore_fault", [None, "missing", "duplicate", "path", "dimension", "provenance", "commit"]
)
def test_real_semantic_generation_uses_its_own_backend_and_matching_summary_ids(
    runtime, monkeypatch, restore_fault
):
    import json
    from types import SimpleNamespace

    from mcp_server.health.repository_readiness import ReadinessClassifier
    from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry

    repo, registry, repo_id, _store, manager = runtime
    ctx, settings = _build_semantic_fixture(runtime, monkeypatch)

    def assert_public_semantic_queries():
        import asyncio
        from urllib.parse import urlencode

        from starlette.requests import Request

        import mcp_server.gateway as gateway
        from mcp_server import ClientSearchOptions, open_client
        from mcp_server.cli.tool_handlers import handle_search_code
        from mcp_server.core.repo_resolver import RepoResolver

        manager.dispatcher._semantic_registry.evict(repo_id)
        with open_client(workspace_root=repo, registry_path=registry.registry_path) as client:
            response = client.search_code(
                ClientSearchOptions(
                    query="concept",
                    semantic=True,
                    source_type="friction",
                    friction_categories=("todo",),
                )
            )
            assert response.code is None, response
            assert len(response.results) == 2
            assert all(row.source_metadata for row in response.results)
        resolver = RepoResolver(registry, manager.store_registry)
        monkeypatch.setattr(gateway, "repo_resolver", resolver)
        monkeypatch.setattr(gateway, "dispatcher", manager.dispatcher)
        monkeypatch.setattr(gateway, "query_cache", None)
        monkeypatch.setattr(gateway, "get_settings", lambda: settings)
        monkeypatch.setattr(gateway, "metrics_collector", MagicMock())
        monkeypatch.setattr(gateway, "business_metrics", MagicMock())

        async def query_transports():
            blocks = await handle_search_code(
                arguments={
                    "query": "concept",
                    "repository": str(repo),
                    "semantic": True,
                    "source_type": "friction",
                    "friction_categories": ["todo"],
                },
                dispatcher=manager.dispatcher,
                repo_resolver=resolver,
            )
            payload = json.loads(blocks[0].text)
            assert len(payload.get("results", [])) == 2, payload
            request = Request(
                {
                    "type": "http",
                    "headers": [],
                    "query_string": urlencode({"repository": str(repo)}).encode(),
                }
            )
            rows = await gateway.search(
                request,
                q="concept",
                semantic=True,
                source_type="friction",
                friction_categories="todo",
                current_user=SimpleNamespace(username="synthetic"),
            )
            assert len(rows) == 2, rows
            assert all(row.get("source_metadata") for row in rows)

        asyncio.run(query_transports())

    if restore_fault is None:
        assert_public_semantic_queries()
    with manager.dispatcher._semantic_registry.lease(repo_id) as indexer:
        points, offset = indexer.qdrant.scroll(indexer.collection, with_payload=True, limit=100)
        assert points and offset is None
        points = [point for point in points if point.id != indexer.PROVENANCE_POINT_ID]
        assert {point.payload["file"] for point in points} == {
            str(repo / "hello.py"),
            str(repo / "same.py"),
        }
        with ctx.sqlite_store._get_connection() as connection:
            first_ids = {row[0] for row in connection.execute("SELECT chunk_id FROM code_chunks")}
            assert len(first_ids) == 2
            assert connection.execute("SELECT COUNT(*) FROM semantic_points").fetchone()[0] > 0
            assert {
                row[0] for row in connection.execute("SELECT collection FROM semantic_points")
            } == {indexer.collection}
        import tarfile

        from mcp_server.artifacts.secure_export import SecureIndexExporter

        archive = repo.parent / "semantic-export.tar.gz"
        SecureIndexExporter(
            repo_path=repo, index_path=ctx.sqlite_store.db_path, semantic_indexer=indexer
        ).create_secure_archive(str(archive))
        extracted = repo.parent / "semantic-extracted"
        extracted.mkdir()
        with tarfile.open(archive) as bundle:
            bundle.extractall(extracted, filter="data")
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    with manager._resolve_ctx(repo_id).sqlite_store._get_connection() as connection:
        assert {
            row[0] for row in connection.execute("SELECT chunk_id FROM code_chunks")
        } == first_ids
    before_path = registry.get(repo_id).index_path
    # Settle prior committed WAL frames before comparing physical archive bytes.
    with closing(sqlite3.connect(before_path)) as connection:
        assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        before_dump = list(connection.iterdump())
    before_bytes = before_path.read_bytes()
    vectors_path = extracted / "semantic-vectors.jsonl"
    vectors = [json.loads(line) for line in vectors_path.read_text().splitlines()]
    if restore_fault == "missing":
        vectors.pop()
    elif restore_fault == "duplicate":
        vectors.append(vectors[0])
    elif restore_fault == "path":
        vectors[0]["payload"]["relative_path"] = "../outside.py"
    elif restore_fault == "dimension":
        vectors[0]["vector"].pop()
    elif restore_fault == "provenance":
        metadata_path = extracted / ".index_metadata.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["semantic_profiles"]["fixture"]["model_version"] = "wrong-revision"
        metadata_path.write_text(json.dumps(metadata))
    vectors_path.write_text("\n".join(json.dumps(point) for point in vectors) + "\n")
    result = manager.restore_verified_artifact(
        repo_id,
        extracted,
        expected_commit="0" * 40 if restore_fault == "commit" else _get_head_commit(repo),
    )
    with closing(sqlite3.connect(before_path)) as connection:
        after_dump = list(connection.iterdump())
    assert after_dump == before_dump
    assert before_path.read_bytes() == before_bytes
    if restore_fault:
        assert result.action == "failed"
        assert registry.get(repo_id).index_path == before_path
        # Nothing touched the published index, so it stays in service.
        assert registry.get(repo_id).staleness_reason is None
        assert result.previous_generation_serving
        assert ReadinessClassifier.classify_registered(registry.get(repo_id)).ready
        return
    assert result.action == "full_index", result.error
    with manager.dispatcher._semantic_registry.lease(repo_id) as indexer:
        points, _ = indexer.qdrant.scroll(indexer.collection, with_vectors=True, limit=100)
        assert len([point for point in points if point.id != indexer.PROVENANCE_POINT_ID]) == 4
    assert_public_semantic_queries()

    current = manager._resolve_ctx(repo_id)
    metadata_file = (
        SemanticIndexerRegistry.generation_root(current.registry_entry) / ".index_metadata.json"
    )
    original_metadata = metadata_file.read_text()
    (repo / ".index_metadata.json").write_text(original_metadata)
    metadata_file.unlink()
    assert not ReadinessClassifier.classify_semantic_registered(
        current.registry_entry, current.sqlite_store
    ).ready
    incomplete = json.loads(original_metadata)
    incomplete["semantic_profiles"]["fixture"].pop("compatibility_fingerprint")
    incomplete["semantic_profiles"]["fixture"].pop("compatibility_hash")
    metadata_file.write_text(json.dumps(incomplete))
    assert not ReadinessClassifier.classify_semantic_registered(
        current.registry_entry, current.sqlite_store
    ).ready
    metadata_file.write_text(original_metadata)
    assert ReadinessClassifier.classify_semantic_registered(
        current.registry_entry, current.sqlite_store
    ).ready


def test_artifact_restore_preserves_local_imports_and_cleanup_debt(runtime, monkeypatch):
    import json
    from datetime import datetime, timezone

    from mcp_server.artifacts.artifact_download import IndexArtifactDownloader
    from mcp_server.artifacts.secure_export import SecureIndexExporter

    repo, registry, repo_id, _original, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    active = manager._resolve_ctx(repo_id)
    extracted = repo.parent / "artifact-fixture"
    extracted.mkdir()
    SecureIndexExporter(repo_path=repo).create_filtered_database(
        active.sqlite_store.db_path, str(extracted / "current.db")
    )
    _seed_retained(active.sqlite_store, repo)
    # Hash the complete committed fixture, not the pre-checkpoint main DB alone.
    with active.sqlite_store._get_connection() as connection:
        assert connection.execute("PRAGMA wal_checkpoint(FULL)").fetchone()[0] == 0
    old_path = registry.get(repo_id).index_path
    before = old_path.read_bytes()
    commit = _get_head_commit(repo)
    (extracted / "artifact-metadata.json").write_text(
        json.dumps({"commit": commit, "timestamp": datetime.now(timezone.utc).isoformat()})
    )
    downloader = IndexArtifactDownloader(repo="fixture/repository", index_manager=manager)
    # The accepted SAFETY suite covers signature/integrity verification before this boundary.
    monkeypatch.setattr(downloader, "download_artifact", lambda *args, **kwargs: extracted)
    result = downloader.download_selected_artifact(
        {"id": 1},
        output_dir=extracted,
        repo_id=repo_id,
        repo_path=repo,
        target_commit=commit,
        tracked_branch="main",
        index_path=old_path,
        index_location=registry.get(repo_id).index_location,
    )
    assert result.installed_items == [str(registry.get(repo_id).index_path)]
    assert registry.get(repo_id).index_path != old_path
    assert old_path.read_bytes() == before
    restored = manager._resolve_ctx(repo_id).sqlite_store
    assert restored.get_chunk_summary("document:fixture")["summary_text"] == "retained summary"
    assert restored.get_semantic_point_ids("fixture", ["document:fixture"]) == [101]
    assert restored.get_pending_vector_deletions()
    assert restored.search_code_fts("hello")


@pytest.mark.parametrize("surface", ["symbol", "code"])
@pytest.mark.parametrize("state", ["match", "no_match", "dirty", "pending", "removed"])
def test_compatibility_coordinator_uses_real_admitted_generations(runtime, surface, state):
    import asyncio

    from mcp_server.dispatcher.cross_repo_coordinator import (
        CrossRepositorySearchCoordinator,
        SearchScope,
    )
    from mcp_server.storage.multi_repo_manager import MultiRepositoryManager

    repo, registry, repo_id, _store, manager = runtime
    (repo / "hello.py").write_text("def indexed_sentinel():\n    return 'indexed_sentinel'\n")
    subprocess.run(["git", "add", "hello.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Synthetic query fixture"], cwd=repo, check=True)
    manager.dispatcher._use_factory = True
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    info = registry.get(repo_id)
    owner = MultiRepositoryManager(central_index_path=registry.registry_path)
    coordinator = CrossRepositorySearchCoordinator(owner)
    query = "absent_sentinel" if state == "no_match" else "indexed_sentinel"
    if state == "dirty":
        (repo / "hello.py").write_text("dirty = 1\n")
    elif state == "pending":
        registry.update_staleness_reason(repo_id, "index_publication_pending")
    elif state == "removed":
        registry.unregister_repository(repo_id)
    try:
        scope = SearchScope(repositories=[repo_id])
        method = (
            coordinator._search_symbol_in_repository
            if surface == "symbol"
            else coordinator._search_code_in_repository
        )
        result = method(query, info, scope)
        if state in {"match", "no_match"}:
            assert result.error is None
            assert bool(result.results) == (state == "match")
        else:
            assert result.results == []
            assert result.code == "index_unavailable"
            assert result.safe_fallback == "native_search"
        public = asyncio.run(getattr(coordinator, f"search_{surface}")(query, scope=scope))
        if state in {"match", "no_match"}:
            assert bool(public.results) == (state == "match")
        else:
            assert public.results == []
            assert public.code == "index_unavailable"
            assert public.safe_fallback == "native_search"
    finally:
        owner.close()


def test_internal_cross_repo_coordinator_does_not_confuse_result_shapes(runtime):
    import asyncio

    from mcp_server.core.errors import MCPError
    from mcp_server.dispatcher.cross_repo_coordinator import (
        CrossRepositoryCoordinator,
        SearchContext,
    )
    from mcp_server.storage.multi_repo_manager import MultiRepositoryManager

    _repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    owner = MultiRepositoryManager(central_index_path=registry.registry_path)
    try:
        coordinator = CrossRepositoryCoordinator(
            owner, enable_semantic=False, enable_reranking=False
        )
        context = SearchContext("hello", "code", repositories=[repo_id], rerank=False)
        results = asyncio.run(coordinator.search(context))
        assert results and results[0].primary_repository == repo_id
        registry.update_staleness_reason(repo_id, "index_publication_pending")
        with pytest.raises(MCPError) as failure:
            asyncio.run(coordinator.search(context))
        assert failure.value.details["code"] == "index_unavailable"
    finally:
        owner.close()


def test_export_snapshots_wal_and_filters_owned_rows_without_leaking_paths(runtime):
    from mcp_server.artifacts.secure_export import SecureIndexExporter

    repo, _registry, _repo_id, store, _manager = runtime
    (repo / "nested").mkdir()
    (repo / "nested" / ".gitignore").write_text("*.py\n!public.py\n")
    repository_id = store.ensure_repository_row(repo)
    for name in ("nested/hidden.py", "nested/public.py"):
        file_id = store.store_file(repository_id, repo / name, name)
        symbol_id = store.store_symbol(file_id, name, "function", 1, 1)
        store.store_chunk(
            file_id=file_id,
            symbol_id=symbol_id,
            content=name,
            content_start=0,
            content_end=len(name),
            line_start=1,
            line_end=1,
            chunk_id=name,
            node_id=name,
            treesitter_file_id=name,
        )
        audit = {"base_url": "http://user:hidden-pw@model.test/v1", "origin": "kept"}
        store.store_chunk_summary(
            name, file_id, 0, len(name), name, "fixture", audit_metadata=audit
        )
        store.upsert_semantic_point("fixture", name, file_id, "fixture")
    target = repo.parent / "export.db"
    exporter = SecureIndexExporter(repo_path=repo, index_path=store.db_path)
    assert exporter.create_filtered_database(store.db_path, str(target)) == (1, 1)
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT relative_path FROM files").fetchall() == [
            ("nested/public.py",)
        ]
        assert connection.execute(
            "SELECT chunk_hash, audit_metadata FROM chunk_summaries"
        ).fetchall() == [("nested/public.py", '{"origin":"kept"}')]
        assert (
            connection.execute("SELECT COUNT(*) FROM pending_vector_deletions").fetchone()[0] == 0
        )
    assert b"hidden-pw" not in target.read_bytes()
    assert not (Path.cwd() / "excluded_files.log").exists()
    assert (
        len(store.get_semantic_point_ids("fixture", ["nested/hidden.py", "nested/public.py"])) == 2
    )


def test_export_explicit_missing_generation_never_falls_back_to_legacy(runtime):
    from mcp_server.artifacts.secure_export import SecureIndexExporter

    repo, _registry, _repo_id, store, _manager = runtime
    SQLiteStore.snapshot_database(Path(store.db_path), repo / "code_index.db")
    with pytest.raises(FileNotFoundError):
        SecureIndexExporter(repo_path=repo, index_path=repo / "absent.db").create_secure_archive(
            str(repo.parent / "archive.tar.gz")
        )


@pytest.mark.parametrize("escape", ["symlink", "parent"])
def test_export_rejects_vector_backend_escaping_generation(runtime, monkeypatch, escape):
    from mcp_server.artifacts.secure_export import SecureIndexExporter

    repo, _registry, _repo_id, store, _manager = runtime
    repository_id = store.ensure_repository_row(repo)
    file_id = store.store_file(repository_id, repo / "hello.py", "hello.py")
    store.store_chunk(
        file_id=file_id,
        content="hello",
        content_start=0,
        content_end=5,
        line_start=1,
        line_end=1,
        chunk_id="hello",
        node_id="hello",
        treesitter_file_id="fixture",
    )
    store.upsert_semantic_point("fixture", "hello", 901, "fixture")
    generation = Path(store.db_path).parent
    outside = generation.parent / "unowned-vectors"
    outside.mkdir()
    backend = generation / "vectors"
    if escape == "symlink":
        backend.symlink_to(outside, target_is_directory=True)
    else:
        backend = generation / ".." / "unowned-vectors"
    exporter = SecureIndexExporter(repo_path=repo, index_path=store.db_path)
    monkeypatch.setattr(
        exporter,
        "read_generation_metadata",
        lambda *args: {
            "semantic_profile": "fixture",
            "collection_name": "fixture",
            "semantic_profiles": {"fixture": {"attested": True}},
            "qdrant_path": str(backend),
        },
    )
    connect = MagicMock(side_effect=AssertionError("Unowned backend opened"))
    monkeypatch.setattr("qdrant_client.QdrantClient", connect)
    with pytest.raises(RuntimeError, match="not owned by this generation"):
        exporter._export_vectors(Path(store.db_path), repo.parent / "vectors.jsonl")
    connect.assert_not_called()


def test_summary_refresh_invalidates_vector_links_and_records_cleanup(runtime):
    repo, _registry, _repo_id, store, _manager = runtime
    repository_id = store.ensure_repository_row(repo)
    file_id = store.store_file(repository_id, repo / "hello.py", "hello.py")
    store.store_chunk(
        file_id=file_id,
        content="hello",
        content_start=0,
        content_end=5,
        line_start=1,
        line_end=1,
        chunk_id="summary-refresh",
        node_id="summary-refresh",
        treesitter_file_id="fixture",
    )
    kwargs = {
        "llm_model": "fixture",
        "profile_id": "fixture",
        "prompt_fingerprint": "fingerprint-a",
        "is_authoritative": True,
    }
    assert store.store_chunk_summary("summary-refresh", file_id, 0, 5, "old", **kwargs)
    store.upsert_semantic_point("fixture", "summary-refresh", 404, "fixture-collection")
    store.upsert_semantic_point("fixture", "summary-refresh:part:0:2", 405, "fixture-collection")
    assert store.store_chunk_summary("summary-refresh", file_id, 0, 5, "old", **kwargs)
    assert store.get_semantic_point_ids("fixture", ["summary-refresh"]) == [404]
    assert store.get_pending_vector_deletions() == []

    assert store.store_chunk_summary("summary-refresh", file_id, 0, 5, "new", **kwargs)
    assert store.get_semantic_point_ids("fixture", ["summary-refresh"]) == []
    assert store.get_semantic_point_ids("fixture", ["summary-refresh:part:0:2"]) == []
    assert [
        (row["point_id"], row["collection"]) for row in store.get_pending_vector_deletions()
    ] == [(404, "fixture-collection"), (405, "fixture-collection")]
    evidence = store.get_semantic_readiness_evidence(
        "fixture", collection="fixture-collection", expected_prompt_fingerprint="fingerprint-a"
    )
    assert evidence["missing_summaries"] == 0
    assert evidence["missing_vectors"] == 1

    with store._get_connection() as connection:
        connection.execute(
            "UPDATE chunk_summaries SET is_authoritative = NULL WHERE chunk_hash = ?",
            ("summary-refresh",),
        )
    evidence = store.get_semantic_readiness_evidence(
        "fixture", collection="fixture-collection", expected_prompt_fingerprint="fingerprint-a"
    )
    assert evidence["missing_summaries"] == 1

    links = [
        ("fixture", "summary-refresh", 406, "fixture-collection"),
        ("fixture", "summary-refresh:part:0:2", 407, "fixture-collection"),
    ]
    assert not store.admit_semantic_point_links(
        links, {"summary-refresh": ("old", True, "fixture", "fingerprint-a")}
    )
    assert store.get_semantic_point_ids("fixture", ["summary-refresh"]) == []
    assert {row["point_id"] for row in store.get_pending_vector_deletions()} == {
        404,
        405,
        406,
        407,
    }

    assert store.store_chunk_summary("summary-refresh", file_id, 0, 5, "new", **kwargs)
    assert store.admit_semantic_point_links(
        links, {"summary-refresh": ("new", True, "fixture", "fingerprint-a")}
    )
    assert store.get_semantic_point_ids("fixture", ["summary-refresh"]) == [406]
    replacement_links = [
        ("fixture", "summary-refresh", 408, "fixture-collection"),
        ("fixture", "summary-refresh:part:0:2", 409, "fixture-collection"),
    ]
    assert store.admit_semantic_point_links(
        replacement_links, {"summary-refresh": ("new", True, "fixture", "fingerprint-a")}
    )
    assert store.get_semantic_point_ids("fixture", ["summary-refresh"]) == [408]
    assert {row["point_id"] for row in store.get_pending_vector_deletions()} >= {406, 407}


def test_hard_delete_records_vector_debt_and_clears_inbound_references(runtime):
    repo, _registry, _repo_id, store, _manager = runtime
    repository_id = store.ensure_repository_row(repo)
    removed = store.store_file(repository_id, repo / "hello.py", "hello.py")
    symbol = store.store_symbol(removed, "removed", "function", 1, 1)
    retained = store.store_file(repository_id, repo / "other.py", "other.py")
    store.store_reference(symbol, retained, 1)
    store.store_chunk(
        file_id=removed,
        content="removed",
        content_start=0,
        content_end=7,
        line_start=1,
        line_end=1,
        chunk_id="removed",
        node_id="removed",
        treesitter_file_id="fixture",
    )
    store.upsert_semantic_point("profile", "removed", 909, "original-owner")
    assert store.remove_file("hello.py", repository_id)
    assert store.get_semantic_point_ids("profile", ["removed"]) == []
    assert store.get_pending_vector_deletions()[0]["collection"] == "original-owner"
    with store._get_connection() as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("drift", ["none", "content", "profile", "prompt", "non_authoritative"])
def test_snapshot_retains_documents_and_only_valid_code_summaries(runtime, tmp_path, drift, caplog):
    repo, registry, repo_id, original, _manager = runtime
    document_id, _ = _seed_retained(original, repo)
    repo_row = original.ensure_repository_row(repo)
    code_id = original.store_file(repo_row, repo / "hello.py", "hello.py")
    original.store_chunk(
        file_id=code_id,
        content="hello",
        content_start=0,
        content_end=5,
        line_start=1,
        line_end=1,
        chunk_id="code:fixture",
        node_id="node:fixture",
        treesitter_file_id="ts:fixture",
    )
    original.store_chunk_summary(
        "code:fixture",
        code_id,
        0,
        5,
        "unchanged summary",
        llm_model="fixture",
        profile_id="fixture",
        is_authoritative=drift != "non_authoritative",
        prompt_fingerprint="fingerprint-a",
    )
    original.upsert_semantic_point("fixture", "code:fixture", 303, "old-collection")
    before = Path(original.db_path).read_bytes()
    destination = tmp_path / "stage.db"
    SQLiteStore.snapshot_database(Path(original.db_path), destination)
    stage = SQLiteStore(str(destination), path_resolver=PathResolver(repo))
    try:
        stage.prepare_generation(
            {
                "hello.py": (
                    "changed"
                    if drift == "content"
                    else hashlib.sha256((repo / "hello.py").read_bytes()).hexdigest()
                )
            },
            "other" if drift == "profile" else "fixture",
            "fingerprint-b" if drift == "prompt" else "fingerprint-a",
        )
        reasons = {
            "profile": "1 from semantic profile 'fixture', not 'other'",
            "prompt": "1 made with another summary model, endpoint or prompt",
        }
        assert [r.getMessage() for r in caplog.records if "saved summaries" in r.getMessage()] == [
            f"Publishing this build drops 1 saved summaries of unchanged files: {reasons[drift]}"
            for _ in range(drift in reasons)
        ]
        assert Path(original.db_path).read_bytes() == before
        assert bool(stage.get_chunk_summary("code:fixture")) is (drift == "none")
        assert stage.get_chunk_summary("document:fixture")["file_id"] == document_id
        assert stage.search_code_fts("retained")
        assert stage.get_semantic_point_ids("fixture", ["document:fixture"]) == [101]
        assert stage.get_semantic_point_ids("fixture", ["code:fixture"]) == []
        assert {row["point_id"] for row in stage.get_pending_vector_deletions()} == {202, 303}
        with stage._get_connection() as connection:
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        stage.close()


def test_generation_removes_stale_auxiliary_bm25_rows_before_file_deletion(runtime, tmp_path):
    from mcp_server.indexer.bm25_indexer import BM25Indexer

    repo, _registry, _repo_id, original, _manager = runtime
    _seed_retained(original, repo)
    row = original.ensure_repository_row(repo)
    original.store_file(row, repo / "obsolete.py", "obsolete.py")
    bm25 = BM25Indexer(original)
    bm25.add_document(str(repo / "obsolete.py"), "obsolete sentinel", {})
    bm25.add_document(str(repo / "imported-note.md"), "retained sentinel", {})
    destination = tmp_path / "stage.db"
    SQLiteStore.snapshot_database(Path(original.db_path), destination)
    stage = SQLiteStore(str(destination), path_resolver=PathResolver(repo))
    try:
        stage.prepare_generation({}, "fixture")
        with stage._get_connection() as connection:
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
            assert [row[0] for row in connection.execute("SELECT filepath FROM bm25_content")] == [
                str(repo / "imported-note.md")
            ]
            assert connection.execute("SELECT COUNT(*) FROM bm25_index_status").fetchone()[0] == 1
    finally:
        stage.close()


@pytest.mark.parametrize("surface", ["symbol", "code"])
@pytest.mark.parametrize("state", ["pending", "generation_race", "ready_no_match"])
def test_legacy_query_entrypoints_recheck_admission(runtime, monkeypatch, surface, state):
    from mcp_server.storage.multi_repo_manager import MultiRepositoryManager

    repo, registry, repo_id, store, _manager = runtime
    _seed_retained(store, repo)
    registry.update_indexed_commit(repo_id, _get_head_commit(repo), branch="main")
    manager = MultiRepositoryManager(registry.registry_path)
    query = (
        manager._search_repository if surface == "symbol" else manager._search_code_in_repository
    )
    method = "search_symbols" if surface == "symbol" else "search_bm25"
    active = registry.get(repo_id)

    def search(*args, **kwargs):
        if state == "generation_race":
            registry.publish_generation(
                repo_id,
                generation="replacement",
                index_path=active.index_path,
                commit=active.current_commit,
                branch="main",
                profile=active.index_profile,
                expected_registration_id=active.registration_id,
                expected_generation=active.index_generation,
            )
        return []

    spy = MagicMock(side_effect=search)
    monkeypatch.setattr(store, method, spy)
    monkeypatch.setattr(manager, "_get_connection", lambda _repo_id: store)
    if state == "pending":
        registry.begin_generation_mutation(
            repo_id,
            expected_registration_id=active.registration_id,
            expected_generation=active.index_generation,
        )
    try:
        result = query(repo_id, "absent", None, 5)
        assert result.results == []
        if state == "ready_no_match":
            assert result.error is None
        else:
            assert result.code == "index_unavailable"
            assert result.safe_fallback == "native_search"
        assert spy.call_count == (0 if state == "pending" else 1)
    finally:
        manager._store_registry.shutdown()


@pytest.mark.parametrize(
    "failure", ["none", "missing_point", "missing_vector", "upsert", "unacknowledged", "cleanup"]
)
@pytest.mark.parametrize("known_paths", [False, True])
def test_retained_vector_copy_uses_real_generation_clients_without_active_mutation(
    runtime, tmp_path, monkeypatch, failure, known_paths
):
    import hashlib

    from qdrant_client import models

    from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry
    from tests.test_embedding_provenance import _FakeProvenanceProvider, _openai_response, _profile

    repo, repos, repo_id, store, manager = runtime
    monkeypatch.delenv("QDRANT_URL", raising=False)
    settings = MagicMock()
    settings.get_semantic_profiles_config.return_value = {"fixture": _profile().to_dict()}
    settings.get_semantic_default_profile.return_value = "fixture"
    monkeypatch.setattr("mcp_server.utils.semantic_indexer_registry.get_settings", lambda: settings)
    monkeypatch.setattr("mcp_server.config.settings.get_settings", lambda: settings)
    monkeypatch.setattr(
        "mcp_server.utils.semantic_indexer.create_embedding_provider",
        lambda **kwargs: _FakeProvenanceProvider(_openai_response),
    )
    registry = SemanticIndexerRegistry(repos)
    manager.dispatcher._semantic_registry = registry
    active = repos.get(repo_id)
    stage = None
    try:
        with registry.lease(repo_id, ctx=manager._resolve_ctx(repo_id)) as original:
            original._prepare_for_writes()
            points = [
                models.PointStruct(
                    id=i,
                    vector=[float(i + 1)] + [1.0] * 7,
                    payload={
                        "sentinel": i,
                        **({"relative_path": "hello.py"} if known_paths or i < 256 else {}),
                    },
                )
                for i in range(257)
            ]
            original.qdrant.upsert(original.collection, points, wait=True)
            for i in range(257):
                store.upsert_semantic_point("fixture", f"document:{i}", i, original.collection)
            original_metadata = Path(original.metadata_file).read_bytes()
            original_db = Path(store.db_path).read_bytes()
            stage_path = tmp_path / "stage.db"
            SQLiteStore.snapshot_database(Path(store.db_path), stage_path)
            stage = SQLiteStore(str(stage_path), path_resolver=PathResolver(repo))
            staged_info = replace(active, index_path=stage_path, index_generation="unpublished")
            ctx = RepoContext(repo_id, stage, repo, "main", staged_info, staging=True)
            with registry.lease(repo_id, ctx=ctx) as staged:
                if failure == "missing_point":
                    original.qdrant.delete(
                        original.collection, models.PointIdsList(points=[256]), wait=True
                    )
                elif failure == "missing_vector":
                    retrieve = original.qdrant.retrieve

                    def without_vector(*args, **kwargs):
                        points = retrieve(*args, **kwargs)
                        points[0].vector = None
                        return points

                    monkeypatch.setattr(original.qdrant, "retrieve", without_vector)
                elif failure == "upsert":
                    monkeypatch.setattr(
                        staged.qdrant, "upsert", MagicMock(side_effect=OSError("write fault"))
                    )
                elif failure == "unacknowledged":
                    from types import SimpleNamespace

                    monkeypatch.setattr(
                        staged.qdrant,
                        "upsert",
                        MagicMock(return_value=SimpleNamespace(status="acknowledged")),
                    )
                if failure in {"none", "cleanup"}:
                    manager._copy_retained_vectors(repo_id, ctx)
                    assert staged.qdrant.count(staged.collection).count == 257
                    for point in staged.qdrant.retrieve(
                        staged.collection, [0, 256], with_vectors=True
                    ):
                        assert point.payload["sentinel"] == point.id
                        source = original.qdrant.retrieve(
                            original.collection, [point.id], with_vectors=True
                        )[0]
                        assert point.vector == pytest.approx(source.vector)
                    with stage._get_connection() as connection:
                        assert {
                            row[0]
                            for row in connection.execute("SELECT collection FROM semantic_points")
                        } == {staged.collection}
                        stage._record_pending_vector_deletions(
                            connection,
                            [
                                {
                                    "profile_id": "fixture",
                                    "chunk_id": "document:0",
                                    "point_id": 0,
                                    "collection": staged.collection,
                                },
                                {
                                    "profile_id": "fixture",
                                    "chunk_id": "old-owner",
                                    "point_id": 0,
                                    "collection": original.collection,
                                },
                            ],
                        )
                        connection.execute(
                            "DELETE FROM semantic_points WHERE chunk_id='document:0'"
                        )
                    if failure == "cleanup":
                        monkeypatch.setattr(
                            staged.qdrant, "delete", MagicMock(side_effect=OSError("delete fault"))
                        )
                        with pytest.raises(RuntimeError):
                            manager._finalize_staged_vectors(repo_id, ctx)
                        assert len(stage.get_pending_vector_deletions()) == 2
                    else:
                        manager._finalize_staged_vectors(repo_id, ctx)
                        assert staged.read_collection_provenance()["corpus_sha256"] == (
                            hashlib.sha256(b"hello.py").hexdigest() if known_paths else None
                        )
                        assert (
                            staged.qdrant.count(staged.collection).count == 257
                        )  # Includes provenance sentinel.
                        assert {
                            row["collection"] for row in stage.get_pending_vector_deletions()
                        } == {original.collection}
                else:
                    with pytest.raises((RuntimeError, OSError)):
                        manager._copy_retained_vectors(repo_id, ctx)
                assert Path(original.metadata_file).read_bytes() == original_metadata
                assert Path(store.db_path).read_bytes() == original_db
                assert original.qdrant.count(original.collection).count == (
                    256 if failure == "missing_point" else 257
                )
                assert repos.get(repo_id).index_generation == active.index_generation
    finally:
        registry.shutdown()
        manager.dispatcher._semantic_registry = None
        if stage is not None:
            stage.close()


def _multi_page_database(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE fixture(payload TEXT)")
        connection.executemany(
            "INSERT INTO fixture VALUES (?)", [("synthetic" * 400,) for _ in range(40)]
        )
        connection.commit()
        return connection.execute("PRAGMA page_count").fetchone()[0]


class _FakeClock:
    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


def test_snapshot_has_no_total_deadline_while_pages_advance(tmp_path, monkeypatch):
    """#112: a slow copy that keeps advancing is not cut off by elapsed time."""
    source = tmp_path / "source.db"
    pages = _multi_page_database(source)
    assert pages > 5
    monkeypatch.setattr(SQLiteStore, "SNAPSHOT_BACKUP_PAGES", 1)
    clock = _FakeClock(step=600.0)  # ten minutes pass on every clock read
    seen = []

    destination = tmp_path / "copy.db"
    SQLiteStore.snapshot_database(
        source,
        destination,
        stall_seconds=120,
        on_progress=lambda done, total: seen.append((done, total)),
        clock=clock,
    )

    assert clock.now > 600.0 * pages
    assert seen[-1] == (pages, pages)
    with closing(sqlite3.connect(destination)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM fixture").fetchone()[0] == 40


def test_snapshot_stall_guard_fails_only_after_the_no_progress_window():
    clock = _FakeClock(step=0.0)
    guard = _SnapshotStallGuard(120, clock=clock)
    guard(0, 30, 40)  # 10 pages copied at t=0
    clock.now = 119.0
    guard(0, 30, 40)  # same count, still inside the window
    clock.now = 119.5
    guard(0, 29, 40)  # advanced: the window restarts
    clock.now = 200.0
    guard(0, 40, 40)  # a restarted backup below the high-water mark is not progress
    clock.now = 239.5
    with pytest.raises(SnapshotStalledError) as stalled:
        guard(0, 40, 40)

    assert isinstance(stalled.value, TimeoutError)
    assert str(stalled.value) == (
        "SQLite generation snapshot made no progress for 120 s at 0/40 pages"
    )
    assert (stalled.value.pages_done, stalled.value.pages_total) == (0, 40)


@pytest.mark.parametrize(
    ("name", "getter", "default", "floor"),
    [
        ("MCP_INDEX_SNAPSHOT_STALL_SECONDS", "get_index_snapshot_stall_seconds", 120, 5),
        ("MCP_INDEX_GIT_TIMEOUT_SECONDS", "get_index_git_timeout_seconds", 300, 10),
    ],
)
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "default"),
        ("1", "floor"),
        ("-5", "floor"),
        ("not-a-number", "default"),
        ("", "default"),
        ("inf", "default"),
        ("-inf", "default"),
        ("1e309", "default"),
        ("nan", "default"),
        ("45.5", 45.5),
        ("600", 600),
    ],
)
def test_rebuild_guard_env_values_are_finite_and_floored(
    monkeypatch, name, getter, default, floor, raw, expected
):
    """#140 review: a non-finite value must not disable stall detection or the git timeout."""
    from mcp_server.config import env_vars

    if raw is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, raw)
    value = getattr(env_vars, getter)()
    assert value == {"default": default, "floor": floor}.get(expected, expected)


def test_snapshot_checkpoint_aborts_within_one_step_and_leaves_destination_unused(
    tmp_path, monkeypatch
):
    source = tmp_path / "source.db"
    _multi_page_database(source)
    original = source.read_bytes()
    monkeypatch.setattr(SQLiteStore, "SNAPSHOT_BACKUP_PAGES", 1)
    calls = []

    def checkpoint():
        calls.append(1)
        raise RuntimeError("synthetic shutdown")

    destination = tmp_path / "copy.db"
    with pytest.raises(RuntimeError, match="synthetic shutdown"):
        SQLiteStore.snapshot_database(source, destination, checkpoint=checkpoint)

    assert len(calls) == 1
    assert source.read_bytes() == original
    with closing(sqlite3.connect(destination)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0


def test_shutdown_during_artifact_schema_upgrade_snapshot(runtime, monkeypatch):
    """#140 review: the legacy-artifact upgrade copy honors shutdown too."""
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    before = registry.get(repo_id)
    extracted = repo.parent / "downloaded"
    extracted.mkdir()
    SQLiteStore.snapshot_database(before.index_path, extracted / "current.db")
    with closing(sqlite3.connect(extracted / "current.db")) as connection:
        connection.execute(
            "DELETE FROM schema_version WHERE version = ?", (SQLiteStore.SCHEMA_VERSION,)
        )
        connection.commit()
        assert connection.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] < (
            SQLiteStore.SCHEMA_VERSION
        )
    original_checkpoint = manager._rebuild_checkpoint
    stages = []

    def checkpoint(stage):
        stages.append(stage)
        if stage == "artifact_upgrade":
            manager.request_shutdown()
        original_checkpoint(stage)

    monkeypatch.setattr(manager, "_rebuild_checkpoint", checkpoint)

    result = manager.restore_verified_artifact(
        repo_id, extracted, expected_commit=before.current_commit
    )

    assert stages.count("artifact_upgrade") == 1
    assert result.action == "failed"
    assert "RebuildShutdownRequested: service shutdown requested before artifact_upgrade" in (
        result.error
    )
    after = registry.get(repo_id)
    assert after.index_path == before.index_path
    assert after.index_generation == before.index_generation
