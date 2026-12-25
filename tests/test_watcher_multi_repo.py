"""Tests for MultiRepositoryWatcher and handler-level branch/gitignore filters."""

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
from watchdog.events import FileCreatedEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent
from watchdog.observers import Observer

from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher.dispatcher_enhanced import IndexResult, IndexResultStatus
from mcp_server.watcher.sweeper import WatcherSweeper
from mcp_server.watcher_multi_repo import MultiRepositoryHandler, MultiRepositoryWatcher
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_repo_context(workspace_root: Path, tracked_branch: str = "main") -> RepoContext:
    store = Mock()
    info = Mock()
    info.tracked_branch = tracked_branch
    info.registration_id = None
    return RepoContext(
        repo_id="deadbeef" * 4,
        sqlite_store=store,
        workspace_root=workspace_root,
        tracked_branch=tracked_branch,
        registry_entry=info,
    )


def _make_registry(repos=None):
    """Return a mock RepositoryRegistry whose get_all_repositories returns repos."""
    registry = Mock()
    repos = repos or {}
    registry.get_all_repositories.return_value = repos
    registry.register_repository.side_effect = lambda path: f"repo-{path}"
    registry.unregister_repository = Mock()
    registry.get_repository.side_effect = lambda repo_id: repos.get(repo_id)
    return registry


def _make_repo_info(path: str, auto_sync: bool = True):
    info = Mock()
    info.path = path
    info.auto_sync = auto_sync
    info.tracked_branch = "main"
    info.registration_id = None
    info.active = True
    return info


@pytest.mark.parametrize("disabled", ["auto_sync", "active"])
def test_sweeper_and_git_monitor_respect_disabled_repository(tmp_path, disabled):
    from mcp_server.watcher_multi_repo import GitMonitor

    info = _make_repo_info(str(tmp_path))
    setattr(info, disabled, False)
    watcher = MultiRepositoryWatcher.__new__(MultiRepositoryWatcher)
    watcher.registry = _make_registry({"repo-1": info})
    watcher.index_manager = Mock()
    watcher.mark_repository_changed = Mock()
    sweeper = watcher._build_default_sweeper()
    assert sweeper._repo_roots_provider() == {}
    watcher._reconcile_repository_drift("repo-1")
    watcher.index_manager.sync_repository_index.assert_not_called()
    monitor = GitMonitor(watcher.registry, Mock())
    monitor._get_current_commit = Mock(return_value="new")
    monitor.last_commits["repo-1"] = "old"
    monitor._check_repositories()
    monitor.callback.assert_not_called()


def test_empty_startup_constructs_sweeper_for_later_registration(tmp_path):
    watcher = MultiRepositoryWatcher.__new__(MultiRepositoryWatcher)
    watcher.registry = _make_registry()
    watcher.index_manager = Mock()
    sweeper = watcher._build_default_sweeper()
    assert sweeper is not None
    assert sweeper._repo_roots_provider() == {}
    watcher.registry.get_all_repositories.return_value = {
        "new-repo": _make_repo_info(str(tmp_path))
    }
    assert sweeper._repo_roots_provider() == {"new-repo": tmp_path}


def _make_dispatcher():
    from mcp_server.dispatcher.dispatcher_enhanced import IndexResult, IndexResultStatus

    d = Mock()
    d.index_file = Mock()
    d.index_file_guarded = Mock(
        return_value=IndexResult(
            status=IndexResultStatus.INDEXED,
            path=Path("/mock"),
            observed_hash="abc",
            actual_hash="abc",
        )
    )
    d.remove_file = Mock(
        return_value=IndexResult(
            status=IndexResultStatus.DELETED,
            path=Path("/mock"),
            observed_hash=None,
            actual_hash=None,
        )
    )
    d.move_file = Mock(
        return_value=IndexResult(
            status=IndexResultStatus.MOVED,
            path=Path("/mock"),
            observed_hash=None,
            actual_hash=None,
        )
    )
    d.evict_repository_state = Mock()
    return d


def test_committed_event_failure_does_not_terminate_observation(tmp_path):
    handler = MultiRepositoryHandler.__new__(MultiRepositoryHandler)
    handler.repo_path = tmp_path
    handler.repo_id = "repo-1"
    handler.ctx = _make_repo_context(tmp_path)
    handler._refresh_context = Mock(return_value=True)
    handler.parent_watcher = Mock()
    sync = handler.parent_watcher.index_manager.sync_repository_index
    sync.side_effect = TimeoutError("writer is busy")
    assert handler._reconcile_committed_event(tmp_path / "source.py") is False
    sync.side_effect = None
    sync.return_value.action = "incremental_update"
    assert handler._reconcile_committed_event(tmp_path / "source.py") is True


def test_watcher_status_uses_stable_membership_snapshot(tmp_path):
    watcher = MultiRepositoryWatcher.__new__(MultiRepositoryWatcher)
    watcher._watch_lock = threading.RLock()
    watcher.watchers = {"repo-1": Mock()}
    watcher.changed_repos = set()
    watcher.registry = Mock()
    watcher.index_manager = Mock()

    def concurrent_removal(repo_id):
        watcher.watchers.clear()
        return _make_repo_info(str(tmp_path))

    watcher.registry.get_repository.side_effect = concurrent_removal
    watcher.index_manager.get_repository_status.return_value = {"ready": True}
    status = watcher.get_status()
    assert status["watching"] == 1
    assert status["repositories"]["repo-1"]["ready"] is True


def _make_repo_resolver(ctx_map=None):
    """Return a mock RepoResolver whose resolve() returns ctx based on path."""
    resolver = Mock()
    ctx_map = ctx_map or {}

    def _resolve(path):
        for root, ctx in ctx_map.items():
            if str(path).startswith(str(root)):
                return ctx
        return None

    resolver.resolve.side_effect = _resolve
    return resolver


def test_watcher_uses_current_generation_and_external_registry_membership(tmp_path, monkeypatch):
    from mcp_server.storage.repository_registry import RepositoryRegistry

    first, first_id = build_temp_repo(tmp_path, "first", seed_files={"seed.py": "first = 1\n"})
    second, second_id = build_temp_repo(tmp_path, "second", seed_files={"seed.py": "second = 2\n"})
    with boot_test_server(tmp_path, [first]) as server:
        dispatcher = _make_dispatcher()
        resolver = server.repo_resolver
        watcher = MultiRepositoryWatcher(
            server.registry,
            dispatcher,
            Mock(
                store_registry=server.store_registry,
                sync_repository_index=Mock(return_value=Mock(action="up_to_date")),
            ),
            repo_resolver=resolver,
            store_registry=server.store_registry,
            sweeper=Mock(),
        )
        monkeypatch.setattr("mcp_server.watcher_multi_repo.Observer", Mock())
        watcher.running = True
        try:
            watcher._reconcile_registry(server.registry.get_all_repositories())
            handler = watcher.watchers[first_id]
            old_store = handler.ctx.sqlite_store
            external = RepositoryRegistry(server.registry.registry_path)
            info = external.get(first_id)
            external.update_indexed_commit(first_id, info.last_indexed_commit, branch="main")
            assert not handler._trigger_reindex_with_ctx(first / "seed.py")
            assert handler.ctx.sqlite_store is not old_store
            dispatcher.index_file_guarded.assert_not_called()
            watcher.index_manager.sync_repository_index.assert_called_once_with(
                first_id, expected_registration_id=info.registration_id, require_auto_sync=True
            )
            external.unregister(first_id)
            assert not handler._trigger_reindex_with_ctx(first / "seed.py")
            external.register_repository(str(second))
            watcher.git_monitor._check_repositories()
            assert set(watcher.watchers) == {second_id}
            assert external.get(first_id) is None
            assert external.get(second_id) is not None
        finally:
            watcher.stop_watching_all()
            watcher.executor.shutdown(wait=True)


def test_index_and_git_writes_never_reach_reconciliation(tmp_path, monkeypatch):
    """Staged-build writes inside the repository are dropped before readiness work (#145).

    The index lives in ``<repo>/.mcp-index``, so every SQLite page write and
    snapshot copy of a rebuild is an inotify event in the watched tree. When
    each one paid for a readiness classification on the single watchdog
    thread, millions queued up and server RSS grew by gigabytes.
    """
    repo, repo_id = build_temp_repo(tmp_path, "repo", seed_files={"seed.py": "x = 1\n"})
    with boot_test_server(tmp_path, [repo]) as server:
        sync = Mock(return_value=Mock(action="up_to_date"))
        watcher = MultiRepositoryWatcher(
            server.registry,
            _make_dispatcher(),
            Mock(store_registry=server.store_registry, sync_repository_index=sync),
            repo_resolver=server.repo_resolver,
            store_registry=server.store_registry,
            sweeper=Mock(),
        )
        monkeypatch.setattr("mcp_server.watcher_multi_repo.Observer", Mock())
        watcher.running = True
        try:
            watcher._reconcile_registry(server.registry.get_all_repositories())
            handler = watcher.watchers[repo_id]
            classify = Mock(wraps=server.repo_resolver.classify)
            monkeypatch.setattr(server.repo_resolver, "classify", classify)
            # The early drop must stop excluded events before reconciliation,
            # not merely before the readiness refresh: ignore-file parsing per
            # event is what let the queue fall behind.
            reconcile = Mock(wraps=handler._reconcile_committed_event)
            monkeypatch.setattr(handler, "_reconcile_committed_event", reconcile)
            import mcp_server.watcher_multi_repo as watcher_module

            walker = Mock(wraps=watcher_module.build_walker_filter)
            monkeypatch.setattr(watcher_module, "build_walker_filter", walker)
            index_dir = repo / ".mcp-index"
            excluded = [
                index_dir / "generations" / f"{'a' * 32}.db",
                index_dir / "generations" / f"{'a' * 32}.db-journal",
                index_dir / ".current.db.staging-x" / "source" / "seed.py",
                repo / ".git" / "index",
            ]
            for _ in range(50):
                for path in excluded:
                    handler.on_any_event(FileModifiedEvent(str(path)))
                    handler.on_any_event(FileCreatedEvent(str(path)))
                    handler.on_any_event(FileDeletedEvent(str(path)))
            # Excluded -> excluded: dropped like any other excluded event.
            handler.on_any_event(FileMovedEvent(str(excluded[1]), str(excluded[0])))

            reconcile.assert_not_called()
            walker.assert_not_called()
            classify.assert_not_called()
            sync.assert_not_called()

            # Excluded -> included: the destination is source, so it reconciles.
            moved_in = repo / "moved_in.py"
            handler.on_any_event(FileMovedEvent(str(excluded[2]), str(moved_in)))
            reconcile.assert_called_once_with(moved_in)
            assert sync.call_count == 1

            # Included -> excluded: the source side is indexed, so moving it
            # out reconciles too. Both ends of a move count (#160).
            reconcile.reset_mock()
            handler.on_any_event(FileMovedEvent(str(repo / "seed.py"), str(excluded[0])))
            reconcile.assert_called_once_with(repo / "seed.py")
            assert sync.call_count == 2

            # A source edit still reconciles.
            reconcile.reset_mock()
            handler.on_any_event(FileModifiedEvent(str(repo / "seed.py")))
            reconcile.assert_called_once_with(repo / "seed.py")
            assert classify.called
            assert sync.call_count == 3
        finally:
            watcher.stop_watching_all()
            watcher.executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# SL-1.1 tests: handler branch + gitignore filtering
# ---------------------------------------------------------------------------


class TestHandlerBranchFilter:
    """Handler drops event when current_branch != ctx.tracked_branch."""

    def test_drops_event_on_non_tracked_branch(self, tmp_path):
        dispatcher = _make_dispatcher()
        ctx = _make_repo_context(tmp_path, tracked_branch="main")

        # current branch = "feature", tracked = "main" → event should be dropped
        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="feature\n", returncode=0),
        ):
            handler = MultiRepositoryHandler(
                repo_id="repo-1",
                repo_path=tmp_path,
                parent_watcher=Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None),
                ctx=ctx,
            )
            # Directly call _trigger_reindex (bypasses debounce) to test branch guard
            test_file = tmp_path / "test.py"
            test_file.write_text("x = 1")
            handler._trigger_reindex_with_ctx(test_file)

        dispatcher.index_file.assert_not_called()
        dispatcher.remove_file.assert_not_called()

    def test_allows_event_on_tracked_branch(self, tmp_path):
        dispatcher = _make_dispatcher()
        ctx = _make_repo_context(tmp_path, tracked_branch="main")

        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="main\n", returncode=0),
        ):
            handler = MultiRepositoryHandler(
                repo_id="repo-1",
                repo_path=tmp_path,
                parent_watcher=Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None),
                ctx=ctx,
            )
            test_file = tmp_path / "test.py"
            test_file.write_text("x = 1")
            handler._trigger_reindex_with_ctx(test_file)

        dispatcher.remove_file.assert_called_once_with(ctx, test_file)
        dispatcher.index_file_guarded.assert_called_once()
        call_args = dispatcher.index_file_guarded.call_args[0]
        assert call_args[0] is ctx
        assert call_args[1] == test_file
        assert isinstance(call_args[2], str) and len(call_args[2]) == 64  # sha256 hex


class TestHandlerGitignoreFilter:
    """Handler drops event when path matches repo .gitignore."""

    def test_drops_event_matching_gitignore(self, tmp_path):
        dispatcher = _make_dispatcher()
        ctx = _make_repo_context(tmp_path, tracked_branch="main")

        # Write a .gitignore that ignores *.log files
        (tmp_path / ".gitignore").write_text("*.log\n")

        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="main\n", returncode=0),
        ):
            handler = MultiRepositoryHandler(
                repo_id="repo-1",
                repo_path=tmp_path,
                parent_watcher=Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None),
                ctx=ctx,
            )
            ignored_file = tmp_path / "debug.log"
            ignored_file.write_text("log content")
            # Treat .log as code extension by patching code_extensions
            handler.code_extensions = {".log", ".py"}
            handler._trigger_reindex_with_ctx(ignored_file)

        dispatcher.index_file.assert_not_called()

    def test_allows_event_not_matching_gitignore(self, tmp_path):
        dispatcher = _make_dispatcher()
        ctx = _make_repo_context(tmp_path, tracked_branch="main")

        (tmp_path / ".gitignore").write_text("*.log\n")

        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="main\n", returncode=0),
        ):
            handler = MultiRepositoryHandler(
                repo_id="repo-1",
                repo_path=tmp_path,
                parent_watcher=Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None),
                ctx=ctx,
            )
            allowed_file = tmp_path / "app.py"
            allowed_file.write_text("x = 1")
            handler._trigger_reindex_with_ctx(allowed_file)

        dispatcher.remove_file.assert_called_once_with(ctx, allowed_file)
        dispatcher.index_file_guarded.assert_called_once()
        call_args = dispatcher.index_file_guarded.call_args[0]
        assert call_args[0] is ctx
        assert call_args[1] == allowed_file
        assert isinstance(call_args[2], str) and len(call_args[2]) == 64


class TestWatcherMutationTruth:
    def test_created_event_skipped_guarded_index_does_not_mark_repo_changed(self, tmp_path):
        dispatcher = _make_dispatcher()
        dispatcher.index_file_guarded.return_value = IndexResult(
            status=IndexResultStatus.NOT_FOUND,
            path=tmp_path / "test.py",
            observed_hash="abc",
            actual_hash=None,
            error="skip",
        )
        parent = Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None)
        ctx = _make_repo_context(tmp_path, tracked_branch="main")

        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="main\n", returncode=0),
        ):
            handler = MultiRepositoryHandler("repo-1", tmp_path, parent, ctx=ctx)
            test_file = tmp_path / "test.py"
            test_file.write_text("x = 1")
            handler.on_any_event(FileCreatedEvent(str(test_file)))

        parent.mark_repository_changed.assert_not_called()

    def test_deleted_event_not_found_does_not_mark_repo_changed(self, tmp_path):
        dispatcher = _make_dispatcher()
        dispatcher.remove_file.return_value = IndexResult(
            status=IndexResultStatus.NOT_FOUND,
            path=tmp_path / "gone.py",
            observed_hash=None,
            actual_hash=None,
            error="already absent",
        )
        parent = Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None)
        ctx = _make_repo_context(tmp_path, tracked_branch="main")

        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="main\n", returncode=0),
        ):
            handler = MultiRepositoryHandler("repo-1", tmp_path, parent, ctx=ctx)
            deleted_file = tmp_path / "gone.py"
            handler.on_any_event(FileDeletedEvent(str(deleted_file)))

        parent.mark_repository_changed.assert_not_called()

    def test_move_with_missing_destination_uses_delete_recovery(self, tmp_path):
        dispatcher = _make_dispatcher()
        old_path = tmp_path / "old.py"
        old_path.write_text("x = 1")
        new_path = tmp_path / "new.py"
        parent = Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None)
        ctx = _make_repo_context(tmp_path, tracked_branch="main")

        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="main\n", returncode=0),
        ):
            handler = MultiRepositoryHandler("repo-1", tmp_path, parent, ctx=ctx)
            handler.on_any_event(FileMovedEvent(str(old_path), str(new_path)))

        dispatcher.move_file.assert_not_called()
        dispatcher.remove_file.assert_called_once_with(ctx, old_path)
        parent.mark_repository_changed.assert_called_once_with("repo-1")

    def test_failed_move_retries_new_path(self, tmp_path):
        dispatcher = _make_dispatcher()
        old_path = tmp_path / "old.py"
        new_path = tmp_path / "new.py"
        new_path.write_text("x = 1\n")
        dispatcher.move_file.return_value = IndexResult(
            status=IndexResultStatus.ERROR,
            path=new_path,
            observed_hash=None,
            actual_hash=None,
            error="Required semantic mutation did not complete",
        )
        parent = Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None)
        ctx = _make_repo_context(tmp_path)
        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="main\n", returncode=0),
        ):
            handler = MultiRepositoryHandler("repo-1", tmp_path, parent, ctx=ctx)
            handler._trigger_reindex_with_ctx = Mock(return_value=True)
            handler.on_any_event(FileMovedEvent(str(old_path), str(new_path)))
        handler._trigger_reindex_with_ctx.assert_called_once_with(new_path)
        parent.mark_repository_changed.assert_called_once_with("repo-1")

    def test_move_with_missing_destination_only_marks_changed_on_successful_delete(self, tmp_path):
        dispatcher = _make_dispatcher()
        dispatcher.remove_file.return_value = IndexResult(
            status=IndexResultStatus.NOT_FOUND,
            path=tmp_path / "old.py",
            observed_hash=None,
            actual_hash=None,
            error="already absent",
        )
        old_path = tmp_path / "old.py"
        old_path.write_text("x = 1")
        new_path = tmp_path / "new.py"
        parent = Mock(dispatcher=dispatcher, query_cache=None, path_resolver=None)
        ctx = _make_repo_context(tmp_path, tracked_branch="main")

        with patch(
            "mcp_server.watcher_multi_repo.subprocess.run",
            return_value=Mock(stdout="main\n", returncode=0),
        ):
            handler = MultiRepositoryHandler("repo-1", tmp_path, parent, ctx=ctx)
            handler.on_any_event(FileMovedEvent(str(old_path), str(new_path)))

        dispatcher.move_file.assert_not_called()
        dispatcher.remove_file.assert_called_once_with(ctx, old_path)
        parent.mark_repository_changed.assert_not_called()


# ---------------------------------------------------------------------------
# SL-1.1 tests: MultiRepositoryWatcher lifecycle
# ---------------------------------------------------------------------------


class TestMultiRepositoryWatcherLifecycle:
    """MultiRepositoryWatcher observer management."""

    def test_default_sweeper_is_created_when_store_registry_available(self, tmp_path):
        repo1 = tmp_path / "repo1"
        repo1.mkdir()
        repos = {"repo-1": _make_repo_info(str(repo1))}
        registry = _make_registry(repos)
        index_manager = Mock()
        index_manager.store_registry = Mock()
        index_manager.store_registry.get.return_value = Mock()

        watcher = MultiRepositoryWatcher(registry, _make_dispatcher(), index_manager)

        assert isinstance(watcher.sweeper, WatcherSweeper)

    def test_explicit_sweeper_is_honored(self, tmp_path):
        registry = _make_registry({})
        index_manager = Mock()
        explicit_sweeper = Mock()

        watcher = MultiRepositoryWatcher(
            registry,
            _make_dispatcher(),
            index_manager,
            sweeper=explicit_sweeper,
        )

        assert watcher.sweeper is explicit_sweeper

    def test_default_sweeper_starts_and_stops_with_watcher(self, tmp_path):
        registry = _make_registry({})
        index_manager = Mock()
        explicit_sweeper = Mock()
        watcher = MultiRepositoryWatcher(
            registry,
            _make_dispatcher(),
            index_manager,
            sweeper=explicit_sweeper,
        )

        watcher.start_watching_all()
        watcher.stop_watching_all()

        explicit_sweeper.start.assert_called_once()
        explicit_sweeper.stop.assert_called_once()

    def test_start_watching_all_spawns_one_observer_per_repo(self, tmp_path):
        repo1 = tmp_path / "repo1"
        repo2 = tmp_path / "repo2"
        repo1.mkdir()
        repo2.mkdir()

        repos = {
            "repo-1": _make_repo_info(str(repo1)),
            "repo-2": _make_repo_info(str(repo2)),
        }
        registry = _make_registry(repos)
        dispatcher = _make_dispatcher()
        index_manager = Mock()

        ctx1 = _make_repo_context(repo1)
        ctx2 = _make_repo_context(repo2)
        resolver = _make_repo_resolver({repo1: ctx1, repo2: ctx2})

        store_registry = Mock()
        plugin_registry = Mock()
        semantic_registry = Mock()
        watcher = MultiRepositoryWatcher(
            registry,
            dispatcher,
            index_manager,
            repo_resolver=resolver,
            store_registry=store_registry,
            plugin_set_registry=plugin_registry,
            semantic_indexer_registry=semantic_registry,
        )

        try:
            watcher.start_watching_all()
            time.sleep(0.1)
            assert len(watcher.observers) == 2
            for obs in watcher.observers.values():
                assert isinstance(obs, Observer)
                assert obs.is_alive()
        finally:
            watcher.stop_watching_all()


class TestArtifactPublishTriggers:
    """Watcher publishes only after successful mutating sync actions."""

    def _watcher_for_sync(self, tmp_path, action, files_processed=1):
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        repo_info = _make_repo_info(str(repo_path))
        repo_info.artifact_enabled = True
        repo_info.index_location = str(repo_path / ".mcp-index")
        repo_info.index_path = repo_path / ".mcp-index" / "current.db"
        repos = {"repo-1": repo_info}
        registry = _make_registry(repos)
        registry.update_artifact_state = Mock()
        index_manager = Mock()
        index_manager.sync_repository_index.return_value = type(
            "Result",
            (),
            {
                "action": action,
                "files_processed": files_processed,
                "duration_seconds": 0.1,
                "commit": "synced123",
            },
        )()
        artifact_manager = Mock()
        artifact_manager.create_commit_artifact.return_value = repo_path / "artifact.tar.gz"
        artifact_manager.cleanup_old_artifacts.return_value = 0
        watcher = MultiRepositoryWatcher(
            registry,
            _make_dispatcher(),
            index_manager,
            artifact_manager=artifact_manager,
            sweeper=Mock(),
        )
        watcher._artifact_publisher = Mock()
        watcher.dispatcher._semantic_registry = None
        return watcher, registry, artifact_manager

    @pytest.mark.parametrize("action", ["full_index", "incremental_update"])
    def test_mutating_sync_actions_publish_once(self, tmp_path, action):
        watcher, registry, artifact_manager = self._watcher_for_sync(tmp_path, action)

        watcher._sync_repository("repo-1", "callback123")

        artifact_manager.create_commit_artifact.assert_not_called()
        watcher._artifact_publisher.publish_on_reindex.assert_called_once_with(
            "repo-1",
            "synced123",
            tracked_branch="main",
            index_location=str(tmp_path / "repo" / ".mcp-index"),
            index_path=tmp_path / "repo" / ".mcp-index" / "current.db",
            repo_path=str(tmp_path / "repo"),
            semantic_indexer=None,
        )
        registry.update_artifact_state.assert_any_call(
            "repo-1",
            expected_owner=registry.get_repository("repo-1"),
            last_published_commit="synced123",
            artifact_health="published",
        )

    def test_publish_leases_semantic_indexer_with_resolved_store(self, tmp_path):
        from contextlib import contextmanager

        watcher, registry, _ = self._watcher_for_sync(tmp_path, "full_index")
        repo = registry.get_repository("repo-1")
        ctx = _make_repo_context(Path(repo.path))
        ctx.registry_entry.registration_id = repo.registration_id
        watcher.repo_resolver = Mock()
        watcher.repo_resolver.resolve.return_value = ctx

        @contextmanager
        def lease(repo_id, *, ctx):
            assert repo_id == "repo-1"
            assert ctx.sqlite_store is not None
            yield "semantic-indexer"

        watcher.dispatcher._semantic_registry = Mock(lease=lease)
        watcher._sync_repository("repo-1", "callback123")

        watcher.repo_resolver.resolve.assert_called_once_with(repo.path)
        assert (
            watcher._artifact_publisher.publish_on_reindex.call_args.kwargs["semantic_indexer"]
            == "semantic-indexer"
        )

    def test_publish_refuses_unscoped_semantic_owner(self, tmp_path):
        watcher, registry, _ = self._watcher_for_sync(tmp_path, "full_index")
        semantic = Mock()
        watcher.dispatcher._semantic_registry = semantic

        watcher._sync_repository("repo-1", "callback123")

        semantic.lease.assert_not_called()
        watcher._artifact_publisher.publish_on_reindex.assert_not_called()
        registry.update_artifact_state.assert_called_once_with(
            "repo-1",
            expected_owner=registry.get_repository("repo-1"),
            artifact_health="publish_failed",
        )

    @pytest.mark.parametrize("action", ["wrong_branch", "up_to_date", "downloaded", "failed"])
    def test_non_mutating_sync_actions_do_not_publish(self, tmp_path, action):
        watcher, _registry, artifact_manager = self._watcher_for_sync(tmp_path, action)

        watcher._sync_repository("repo-1", "callback123")

        artifact_manager.create_commit_artifact.assert_not_called()
        watcher._artifact_publisher.publish_on_reindex.assert_not_called()

    def test_index_with_unfinished_semantic_work_is_not_published(self, tmp_path):
        watcher, _registry, _ = self._watcher_for_sync(tmp_path, "incremental_update")
        outcome = watcher.index_manager.sync_repository_index.return_value
        outcome.semantic_incomplete = {"stage": "failed", "error": "provider is down"}

        watcher._sync_repository("repo-1", "callback123")

        watcher._artifact_publisher.publish_on_reindex.assert_not_called()

    def test_remote_publish_failure_records_publish_failed(self, tmp_path):
        watcher, registry, artifact_manager = self._watcher_for_sync(tmp_path, "full_index")
        watcher._artifact_publisher.publish_on_reindex.side_effect = RuntimeError("boom")

        watcher._sync_repository("repo-1", "callback123")

        artifact_manager.create_commit_artifact.assert_not_called()
        registry.update_artifact_state.assert_any_call(
            "repo-1",
            expected_owner=registry.get_repository("repo-1"),
            artifact_health="publish_failed",
        )

    def test_local_only_health_is_reserved_for_no_remote_publisher(self, tmp_path):
        watcher, registry, artifact_manager = self._watcher_for_sync(tmp_path, "full_index")
        watcher._artifact_publisher = None

        watcher._sync_repository("repo-1", "callback123")

        artifact_manager.create_commit_artifact.assert_not_called()
        registry.update_artifact_state.assert_any_call(
            "repo-1",
            expected_owner=registry.get_repository("repo-1"),
            artifact_health="local_only",
        )
        assert all(
            "last_published_commit" not in call.kwargs
            for call in registry.update_artifact_state.call_args_list
        )

    def test_add_repository_after_start_begins_watching(self, tmp_path):
        repo1 = tmp_path / "repo1"
        repo1.mkdir()
        new_repo = tmp_path / "new_repo"
        new_repo.mkdir()

        repos = {"repo-1": _make_repo_info(str(repo1))}
        registry = _make_registry(repos)
        registry.register_repository.side_effect = None
        registry.register_repository.return_value = "repo-new"

        dispatcher = _make_dispatcher()
        index_manager = Mock()

        ctx1 = _make_repo_context(repo1)
        ctx_new = _make_repo_context(new_repo)
        resolver = _make_repo_resolver({repo1: ctx1, new_repo: ctx_new})

        watcher = MultiRepositoryWatcher(
            registry, dispatcher, index_manager, repo_resolver=resolver
        )

        try:
            watcher.start_watching_all()
            time.sleep(0.1)
            assert len(watcher.observers) == 1

            watcher.add_repository(str(new_repo))
            time.sleep(0.1)
            assert len(watcher.observers) == 2
            assert "repo-new" in watcher.observers
            assert watcher.observers["repo-new"].is_alive()
        finally:
            watcher.stop_watching_all()

    def test_remove_repository_stops_only_its_observer(self, tmp_path):
        repo1 = tmp_path / "repo1"
        repo2 = tmp_path / "repo2"
        repo1.mkdir()
        repo2.mkdir()

        repos = {
            "repo-1": _make_repo_info(str(repo1)),
            "repo-2": _make_repo_info(str(repo2)),
        }
        registry = _make_registry(repos)
        dispatcher = _make_dispatcher()
        index_manager = Mock()

        ctx1 = _make_repo_context(repo1)
        ctx2 = _make_repo_context(repo2)
        resolver = _make_repo_resolver({repo1: ctx1, repo2: ctx2})

        store_registry = Mock()
        plugin_registry = Mock()
        semantic_registry = Mock()
        watcher = MultiRepositoryWatcher(
            registry,
            dispatcher,
            index_manager,
            repo_resolver=resolver,
            store_registry=store_registry,
            plugin_set_registry=plugin_registry,
            semantic_indexer_registry=semantic_registry,
        )

        try:
            watcher.start_watching_all()
            time.sleep(0.1)
            assert len(watcher.observers) == 2

            obs2 = watcher.observers["repo-2"]
            watcher.remove_repository("repo-2")
            time.sleep(0.2)

            assert "repo-2" not in watcher.observers
            assert not obs2.is_alive()
            # repo-1 observer still running
            assert "repo-1" in watcher.observers
            assert watcher.observers["repo-1"].is_alive()
            store_registry.close.assert_called_once_with(
                "repo-2", expected_owner=ctx2.registry_entry
            )
            plugin_registry.evict.assert_not_called()
            semantic_registry.evict.assert_called_once_with(
                "repo-2", expected_owner=ctx2.registry_entry
            )
            dispatcher.evict_repository_state.assert_called_once_with(
                "repo-2", repo_root=Path(repos["repo-2"].path), expected_owner=ctx2.registry_entry
            )
        finally:
            watcher.stop_watching_all()

    def test_stop_watching_all_joins_all_observers(self, tmp_path):
        repo1 = tmp_path / "repo1"
        repo1.mkdir()

        repos = {"repo-1": _make_repo_info(str(repo1))}
        registry = _make_registry(repos)
        dispatcher = _make_dispatcher()
        index_manager = Mock()

        ctx1 = _make_repo_context(repo1)
        resolver = _make_repo_resolver({repo1: ctx1})

        watcher = MultiRepositoryWatcher(
            registry, dispatcher, index_manager, repo_resolver=resolver
        )
        watcher.start_watching_all()
        time.sleep(0.1)

        obs = list(watcher.observers.values())
        assert all(o.is_alive() for o in obs)

        watcher.stop_watching_all()
        time.sleep(0.3)

        assert all(not o.is_alive() for o in obs), "Observers still alive after stop_watching_all"

    def test_only_auto_sync_repos_are_watched(self, tmp_path):
        repo1 = tmp_path / "repo1"
        repo2 = tmp_path / "repo2"
        repo1.mkdir()
        repo2.mkdir()

        repos = {
            "repo-1": _make_repo_info(str(repo1), auto_sync=True),
            "repo-2": _make_repo_info(str(repo2), auto_sync=False),
        }
        registry = _make_registry(repos)
        dispatcher = _make_dispatcher()
        index_manager = Mock()

        ctx1 = _make_repo_context(repo1)
        resolver = _make_repo_resolver({repo1: ctx1})

        watcher = MultiRepositoryWatcher(
            registry, dispatcher, index_manager, repo_resolver=resolver
        )

        try:
            watcher.start_watching_all()
            time.sleep(0.1)
            assert len(watcher.observers) == 1
            assert "repo-1" in watcher.observers
            assert "repo-2" not in watcher.observers
        finally:
            watcher.stop_watching_all()
