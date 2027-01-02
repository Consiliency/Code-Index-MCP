"""Tests for GitAwareIndexManager branch-change reindex guard (SL-3)."""

import json
import multiprocessing
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from inspect import signature
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock

import pytest

from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher.dispatcher_enhanced import IndexResult, IndexResultStatus
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadinessState,
)
from mcp_server.storage.git_index_manager import (
    ChangeSet,
    GitAwareIndexManager,
    IndexSyncResult,
    UpdateResult,
    should_reindex_for_branch,
)
from mcp_server.storage.multi_repo_manager import RepositoryInfo
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.storage.store_registry import StoreRegistry
from mcp_server.watcher.ref_poller import RefPoller

# ---------------------------------------------------------------------------
# SL-3.1a: should_reindex_for_branch unit tests
# ---------------------------------------------------------------------------


def test_should_reindex_same_branch():
    assert should_reindex_for_branch("main", "main") is True


def test_should_reindex_different_branch():
    assert should_reindex_for_branch("feature/noise", "main") is False


def test_should_reindex_no_current_branch():
    assert should_reindex_for_branch(None, "main") is False


def test_should_reindex_no_tracked_branch():
    assert should_reindex_for_branch("main", None) is False


def test_sync_all_repositories_signature_no_longer_advertises_parallel():
    params = signature(GitAwareIndexManager.sync_all_repositories).parameters
    assert "parallel" not in params


def test_changed_files_excludes_internal_index_state_and_preserves_rename_edges(
    tmp_path, monkeypatch
):
    detected = [
        SimpleNamespace(change_type="added", path=".mcp-index/trace.json", old_path=None),
        SimpleNamespace(change_type="added", path="src/new.py", old_path=None),
        SimpleNamespace(change_type="modified", path=".venv/cache.py", old_path=None),
        SimpleNamespace(change_type="deleted", path="src/old.py", old_path=None),
        SimpleNamespace(
            change_type="renamed", path="src/from_state.py", old_path=".indexes/from.py"
        ),
        SimpleNamespace(change_type="renamed", path="build/to.py", old_path="src/to_state.py"),
        SimpleNamespace(change_type="renamed", path="src/new_name.py", old_path="src/name.py"),
        SimpleNamespace(
            change_type="renamed", path=".mcp-index/new.json", old_path=".indexes/old.json"
        ),
    ]
    detector = MagicMock()
    detector.get_changes_since_commit.return_value = detected
    monkeypatch.setattr(
        "mcp_server.storage.git_index_manager.ChangeDetector", lambda _repo_path: detector
    )

    changes = GitAwareIndexManager._get_changed_files(
        MagicMock(), tmp_path, "from-commit", "to-commit"
    )

    assert changes.added == ["src/new.py", "src/from_state.py"]
    assert changes.modified == []
    assert changes.deleted == ["src/old.py", "src/to_state.py"]
    assert changes.renamed == [("src/name.py", "src/new_name.py")]


# ---------------------------------------------------------------------------
# Helpers for integration tests
# ---------------------------------------------------------------------------


def _make_git_repo(tmp_path: Path) -> Path:
    """Create a git repo with an initial commit and return its path."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True
    )
    (repo / "hello.py").write_text("print('hello')\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def _get_head_commit(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


_FIXED_PROGRESS_COMMIT = "1" * 40


def _make_plain_repo(tmp_path: Path) -> Path:
    """Create an empty repository directory for callback tests that do not invoke Git."""
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


def _make_repo_info(repo: Path, commit: str) -> RepositoryInfo:
    index_dir = repo.parent / "index"
    index_dir.mkdir(exist_ok=True)
    return RepositoryInfo(
        repository_id="test-repo-id",
        name="test-repo",
        path=repo,
        index_path=index_dir / "current.db",
        language_stats={},
        total_files=1,
        total_symbols=0,
        indexed_at=datetime.now(),
        current_commit=commit,
        last_indexed_commit=commit,
        tracked_branch="main",
        current_branch="main",
    )


def _make_manager(registry_mock) -> GitAwareIndexManager:
    return GitAwareIndexManager(registry=registry_mock, dispatcher=MagicMock())


class CtxSignatureDispatcher:
    def __init__(
        self,
        fail_index: set[Path] | None = None,
        index_results: dict[Path, IndexResultStatus] | None = None,
        remove_results: dict[Path, IndexResultStatus] | None = None,
        move_results: dict[tuple[Path, Path], IndexResultStatus] | None = None,
    ) -> None:
        self.calls = []
        self.fail_index = fail_index or set()
        self.index_results = index_results or {}
        self.remove_results = remove_results or {}
        self.move_results = move_results or {}

    def remove_file(self, ctx, path):
        assert isinstance(ctx, RepoContext)
        path = Path(path)
        self.calls.append(("remove", ctx, path))
        status = self.remove_results.get(path, IndexResultStatus.DELETED)
        return IndexResult(status=status, path=path, observed_hash=None, actual_hash=None)

    def move_file(self, ctx, old_path, new_path, content_hash=None):
        assert isinstance(ctx, RepoContext)
        old_path = Path(old_path)
        new_path = Path(new_path)
        self.calls.append(("move", ctx, old_path, new_path, content_hash))
        status = self.move_results.get((old_path, new_path), IndexResultStatus.MOVED)
        return IndexResult(status=status, path=new_path, observed_hash=None, actual_hash=None)

    def index_file(self, ctx, path):
        assert isinstance(ctx, RepoContext)
        path = Path(path)
        if path in self.fail_index:
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=path,
                observed_hash=None,
                actual_hash=None,
                error="boom",
            )
        self.calls.append(("index", ctx, path))
        status = self.index_results.get(path, IndexResultStatus.INDEXED)
        error = "synthetic status" if status is not IndexResultStatus.INDEXED else None
        return IndexResult(
            status=status, path=path, observed_hash=None, actual_hash=None, error=error
        )

    def index_directory(self, ctx, path, recursive=True):
        assert isinstance(ctx, RepoContext)
        self.calls.append(("index_directory", ctx, Path(path), recursive))
        return {"indexed_files": 1, "failed_files": 0, "errors": []}


def _make_ctx(repo_id: str, repo_path: Path, index_path: Path) -> RepoContext:
    store = SQLiteStore(str(index_path))
    return RepoContext(
        repo_id=repo_id,
        sqlite_store=store,
        workspace_root=repo_path,
        tracked_branch="main",
        registry_entry=MagicMock(repository_id=repo_id, path=repo_path),
    )


def _seed_index(index_path: Path, repo_path: Path, relative_path: str) -> None:
    store = SQLiteStore(str(index_path))
    repo_row = store.ensure_repository_row(repo_path, name="test-repo")
    store.store_file(
        repo_row,
        path=repo_path / relative_path,
        relative_path=relative_path,
    )
    store.close()


class DurableFullIndexDispatcher(CtxSignatureDispatcher):
    def index_directory(self, ctx, path, recursive=True):
        row_id = ctx.sqlite_store.ensure_repository_row(ctx.registry_entry.path, name="test-repo")
        ctx.sqlite_store.store_file(
            row_id,
            path=Path(path) / "hello.py",
            relative_path="hello.py",
        )
        return super().index_directory(ctx, path, recursive=recursive)


def _make_rebuild_manager(repo_info: RepositoryInfo, commit: str):
    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}
    registry.update_indexed_commit.return_value = commit

    def update_staleness(_repo_id, reason):
        repo_info.staleness_reason = reason
        return True

    registry.update_staleness_reason.side_effect = update_staleness
    registry.fail_generation_mutation.side_effect = lambda repo_id, **kwargs: update_staleness(
        repo_id, "partial_index_failure"
    )
    manager = GitAwareIndexManager(registry, DurableFullIndexDispatcher())
    manager._resolve_ctx = MagicMock(return_value=None)
    return manager, registry


def _generation_reader(registry_path, repo_id, channel):
    registry = RepositoryRegistry(registry_path)
    stores = StoreRegistry.for_registry(registry)
    old = stores.get(repo_id)
    try:
        with old._get_connection() as connection:
            connection.execute("BEGIN")
            before = [row[0] for row in connection.execute("SELECT relative_path FROM files")]
            channel.send(before)
            assert channel.poll(10)
            assert channel.recv() == "published"
            held = [row[0] for row in connection.execute("SELECT relative_path FROM files")]
        new = stores.get(repo_id)
        with new._get_connection() as connection:
            after = [row[0] for row in connection.execute("SELECT relative_path FROM files")]
        channel.send((held, after, new is not old))
    finally:
        stores.shutdown()
        channel.close()


def _crash_rebuild(registry_path, repo_id):
    manager = GitAwareIndexManager(RepositoryRegistry(registry_path), DurableFullIndexDispatcher())

    def checkpoint(stage):
        if stage == "after_replacement":
            os._exit(37)

    manager._rebuild_checkpoint = checkpoint
    manager.rebuild_repository_index(repo_id)


@pytest.mark.parametrize("crash", [False, True])
def test_generation_publication_with_external_reader_and_restart(tmp_path, crash):
    repo = _make_git_repo(tmp_path)
    registry = RepositoryRegistry(tmp_path / "registry.json")
    repo_id = registry.register_repository(str(repo))
    info = registry.get(repo_id)
    info.index_path.parent.mkdir(parents=True, exist_ok=True)
    _seed_index(info.index_path, repo, "old.py")
    registry.update_indexed_commit(repo_id, _get_head_commit(repo), branch="main")
    original_path = info.index_path
    original_inode = original_path.stat().st_ino
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    reader = context.Process(
        target=_generation_reader, args=(registry.registry_path, repo_id, child)
    )
    reader.start()
    child.close()
    writer = None
    try:
        assert parent.poll(10)
        assert parent.recv() == ["old.py"]
        if crash:
            writer = context.Process(target=_crash_rebuild, args=(registry.registry_path, repo_id))
            writer.start()
            writer.join(10)
            assert writer.exitcode == 37
            restarted = RepositoryRegistry(registry.registry_path).get(repo_id)
            assert restarted.staleness_reason == "index_publication_pending"
            # The killed build never touched the published index, so it stays in service.
            assert ReadinessClassifier.classify_registered(restarted).ready
            assert restarted.index_path == original_path
        else:
            manager = GitAwareIndexManager(registry, DurableFullIndexDispatcher())
            result = manager.rebuild_repository_index(repo_id)
            assert result.action == "full_index", result.error
            restarted = RepositoryRegistry(registry.registry_path).get(repo_id)
            assert restarted.index_path != original_path
            assert ReadinessClassifier.classify_registered(restarted).ready
            parent.send("published")
            assert parent.poll(10)
            assert parent.recv() == (["old.py"], ["hello.py"], True)
            reader.join(10)
            assert reader.exitcode == 0
        assert original_path.stat().st_ino == original_inode
    finally:
        parent.close()
        for worker in (reader, writer):
            if worker is not None:
                if worker.is_alive():
                    worker.terminate()
                worker.join(10)
                worker.close()


def test_staged_rebuild_quarantines_unproven_index_and_publishes(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "full_index", result.error
    assert result.readiness["previous_state"] == "missing_provenance"
    quarantine_path = Path(result.readiness["quarantine_path"])
    assert quarantine_path.exists()
    with sqlite3.connect(repo_info.index_path) as conn:
        paths = {row[0] for row in conn.execute("SELECT relative_path FROM files")}
    assert paths == {"hello.py"}
    registry.publish_generation.assert_called_once()
    assert registry.publish_generation.call_args.kwargs["commit"] == commit
    assert registry.publish_generation.call_args.kwargs["branch"] == "main"
    assert repo_info.index_path.parent.name == "generations"
    assert not list(repo_info.index_path.parent.glob(".current.db.staging-*"))


def test_force_full_removes_tracked_files_excluded_from_index(tmp_path):
    from mcp_server.watcher.sweeper import WatcherSweeper

    repo = _make_git_repo(tmp_path)
    excluded = ("pom.xml", "mcp_validation_results.json", "package.egg-info/info.json")
    for relative in excluded:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "excluded inputs"], cwd=repo, check=True)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    for relative in ("hello.py", *excluded):
        _seed_index(repo_info.index_path, repo, relative)

    initial = SQLiteStore(str(repo_info.index_path))
    initial_sweeper = WatcherSweeper(None, lambda: {"repo": repo}, initial)
    try:
        assert initial_sweeper.sweep_once() == ["repo"]
    finally:
        initial.close()

    manager, _registry = _make_rebuild_manager(repo_info, commit)
    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "full_index", result.error
    with sqlite3.connect(repo_info.index_path) as connection:
        rows = connection.execute(
            "SELECT f.relative_path, r.path FROM files f "
            "LEFT JOIN repositories r ON r.id = f.repository_id"
        ).fetchall()
    assert rows == [("hello.py", str(repo.resolve()))]

    published = SQLiteStore(str(repo_info.index_path))
    drift_calls = []
    sweeper = WatcherSweeper(
        None, lambda: {"repo": repo}, published, on_repository_drift=drift_calls.append
    )
    try:
        assert sweeper.sweep_once() == []
        assert sweeper.sweep_once() == []
        assert drift_calls == []
    finally:
        published.close()


def test_staged_rebuild_bootstraps_missing_index(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    manager, _registry = _make_rebuild_manager(repo_info, commit)

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "full_index", result.error
    assert result.readiness["previous_state"] == "missing_index"
    assert ReadinessClassifier.classify_registered(repo_info).ready is True


@pytest.mark.parametrize(
    "damage",
    [
        "corrupt_sqlite",
        "index_empty",
        "missing_schema",
        "missing_provenance",
        "scheme_mismatch",
        "index_rebuilding",
    ],
)
def test_unchanged_commit_sync_repairs_nonready_database(tmp_path, damage):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    info = _make_repo_info(repo, commit)
    _seed_index(info.index_path, repo, "hello.py")
    if damage == "corrupt_sqlite":
        info.index_path.write_bytes(b"synthetic corrupt database")
    elif damage == "missing_provenance":
        info.last_indexed_commit = None
    else:
        with sqlite3.connect(info.index_path) as connection:
            if damage == "index_empty":
                connection.execute("UPDATE files SET is_deleted=1")
            elif damage == "missing_schema":
                connection.execute("DROP TABLE schema_version")
            else:
                key = (
                    "chunk_identity_scheme"
                    if damage == "scheme_mismatch"
                    else "chunk_scheme_rebuild_target"
                )
                connection.execute(
                    "INSERT OR REPLACE INTO index_config(config_key,config_value) VALUES (?,?)",
                    (key, "synthetic-incompatible-scheme"),
                )
    assert ReadinessClassifier.classify_registered(info).state.value == damage
    previous = info.index_path
    manager, _registry = _make_rebuild_manager(info, commit)
    result = manager.sync_repository_index(info.repository_id)
    assert result.action == "full_index", result.error
    assert info.index_path != previous
    assert ReadinessClassifier.classify_registered(info).ready


def test_staged_rebuild_populates_empty_index(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    SQLiteStore(str(repo_info.index_path)).close()
    manager, _registry = _make_rebuild_manager(repo_info, commit)

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "full_index", result.error
    assert result.readiness["previous_state"] == "index_empty"
    assert ReadinessClassifier.classify_registered(repo_info).ready is True


def test_staged_rebuild_refreshes_stale_index(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-commit"
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, _registry = _make_rebuild_manager(repo_info, commit)

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "full_index", result.error
    assert result.readiness["previous_state"] == "stale_commit"
    assert ReadinessClassifier.classify_registered(repo_info).ready is True


def test_staged_rebuild_quarantines_corrupt_bytes_without_reopening_them(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    corrupt_bytes = b"not-a-sqlite-database"
    repo_info.index_path.write_bytes(corrupt_bytes)
    manager, _registry = _make_rebuild_manager(repo_info, commit)

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "full_index", result.error
    assert result.readiness["previous_state"] == "corrupt_sqlite"
    quarantine_path = Path(result.readiness["quarantine_path"])
    assert quarantine_path.read_bytes() == corrupt_bytes
    manager._resolve_ctx.assert_not_called()
    assert ReadinessClassifier.classify_registered(repo_info).ready is True


def test_staged_rebuild_failure_before_replacement_preserves_active_bytes(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    original = repo_info.index_path.read_bytes()
    manager, registry = _make_rebuild_manager(repo_info, commit)

    def checkpoint(stage):
        if stage == "before_replacement":
            raise RuntimeError(stage)

    manager._rebuild_checkpoint = MagicMock(side_effect=checkpoint)

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    assert repo_info.index_path.read_bytes() == original
    registry.update_indexed_commit.assert_not_called()
    assert repo_info.staleness_reason == "partial_index_failure"


@pytest.mark.parametrize("failure_stage", ["after_replacement", "before_provenance"])
def test_staged_rebuild_interrupted_publication_remains_non_ready(tmp_path, failure_stage):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)

    def checkpoint(stage):
        if stage == failure_stage:
            raise RuntimeError(stage)

    manager._rebuild_checkpoint = MagicMock(side_effect=checkpoint)

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    assert repo_info.staleness_reason == "partial_index_failure"
    readiness = ReadinessClassifier.classify_registered(repo_info)
    assert readiness.state == RepositoryReadinessState.MISSING_PROVENANCE
    registry.update_indexed_commit.assert_not_called()


def _arm_git_timeout_after(manager, stage):
    """Make every git command time out once ``stage``'s checkpoint has passed."""
    original_checkpoint = manager._rebuild_checkpoint
    original_run_git = manager._run_git
    armed = []

    def checkpoint(name):
        original_checkpoint(name)
        if name == stage:
            armed.append(name)

    def run_git(args, cwd, **kwargs):
        if armed:
            raise subprocess.TimeoutExpired(["git", *args], 300)
        return original_run_git(args, cwd, **kwargs)

    manager._rebuild_checkpoint = checkpoint
    manager._run_git = run_git


def test_provenance_git_timeout_is_described_not_reported_as_repository_change(tmp_path):
    """#112: a slow ``git diff --quiet`` must not discard a finished rebuild as changed."""
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    original = repo_info.index_path
    manager, registry = _make_rebuild_manager(repo_info, commit)
    _arm_git_timeout_after(manager, "before_provenance")

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    assert result.error.startswith(
        "Staged rebuild failed (StagedRebuildError: "
        "Git source check exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS)"
    )
    assert "Repository changed" not in result.error
    registry.publish_generation.assert_not_called()
    assert repo_info.index_path == original


def test_admission_git_timeout_fails_without_stale_commit_refusal(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)
    manager._run_git = MagicMock(side_effect=subprocess.TimeoutExpired(["git"], 300))

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    assert result.code != RepositoryReadinessState.STALE_COMMIT.value
    assert "Git source check exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS" in result.error
    registry.begin_generation_mutation.assert_not_called()


def test_committed_input_git_timeout_is_described(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)
    _arm_git_timeout_after(manager, "snapshot_inputs")

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    assert result.error.startswith(
        "Staged rebuild failed (StagedRebuildError: "
        "Committed input snapshot exceeded MCP_INDEX_GIT_TIMEOUT_SECONDS)"
    )
    assert repo_info.staleness_reason == "partial_index_failure"
    registry.publish_generation.assert_not_called()


def test_shutdown_during_generation_snapshot_leaves_active_generation(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    active = repo_info.index_path
    original = active.read_bytes()
    manager, registry = _make_rebuild_manager(repo_info, commit)
    original_checkpoint = manager._rebuild_checkpoint

    def checkpoint(stage):
        if stage == "snapshot_generation":
            manager.request_shutdown()
        original_checkpoint(stage)

    manager._rebuild_checkpoint = checkpoint

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    assert result.error.startswith(
        "Staged rebuild failed (RebuildShutdownRequested: "
        "service shutdown requested before snapshot_generation)"
    )
    assert repo_info.index_path == active
    assert active.read_bytes() == original
    registry.publish_generation.assert_not_called()
    assert not list(active.parent.glob(".current.db.staging-*"))


def test_snapshot_stall_is_described_and_failed_trace_starts_fresh(tmp_path, monkeypatch):
    """#112: the stall text reaches the operator; a failed run inherits no old fields."""
    from mcp_server.storage.sqlite_store import SnapshotStalledError

    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)
    # The trace a previous successful force-full run left behind.
    manager._write_force_full_exit_trace(
        repo_info,
        {
            "status": "completed",
            "stage": "force_full_completed",
            "lexical_stage": "completed",
            "lexical_files_completed": 12,
            "semantic_stage": "indexed",
            "summary_passes": 3,
        },
    )

    def stall(source, destination, **kwargs):
        destination.touch()
        raise SnapshotStalledError(120, 10, 40)

    monkeypatch.setattr(SQLiteStore, "snapshot_database", staticmethod(stall))

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "failed"
    assert result.error == (
        "Staged rebuild failed (SnapshotStalledError: "
        "SQLite generation snapshot made no progress for 120 s at 10/40 pages)"
    )
    registry.publish_generation.assert_not_called()
    trace = json.loads(
        (Path(repo_info.index_location) / "force_full_exit_trace.json").read_text("utf-8")
    )
    assert trace["stage"] == "force_full_failed"
    assert trace["current_commit"] == commit
    for inherited in (
        "lexical_stage",
        "lexical_files_completed",
        "semantic_stage",
        "summary_passes",
    ):
        assert inherited not in trace
    assert trace["snapshot_blobs_done"] >= 1


def _seed_previous_successful_trace(manager, repo_info):
    manager._write_force_full_exit_trace(
        repo_info,
        {
            "status": "completed",
            "stage": "force_full_completed",
            "stage_family": "final_closeout",
            "lexical_stage": "completed",
            "lexical_files_completed": 12,
            "semantic_stage": "indexed",
            "summary_passes": 3,
        },
    )


def _read_trace(repo_info):
    return json.loads(
        (Path(repo_info.index_location) / "force_full_exit_trace.json").read_text("utf-8")
    )


_PREVIOUS_RUN_FIELDS = ("lexical_files_completed", "semantic_stage", "summary_passes")


def test_force_full_early_git_timeout_writes_fresh_terminal_trace(tmp_path):
    """#140 review: an attempt that fails before admission must not show the last run."""
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)
    _seed_previous_successful_trace(manager, repo_info)
    manager._run_git = MagicMock(side_effect=subprocess.TimeoutExpired(["git"], 300))

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "failed"
    registry.begin_generation_mutation.assert_not_called()
    trace = _read_trace(repo_info)
    assert trace["status"] == "completed"
    assert trace["stage"] == "force_full_failed"
    assert trace["result_action"] == "failed"
    assert trace["blocker_source"] == "admission"
    assert trace["registration_id"] == repo_info.registration_id
    assert trace["current_commit"] == commit
    assert trace.get("lexical_stage") is None
    for inherited in _PREVIOUS_RUN_FIELDS:
        assert inherited not in trace


def test_force_full_refusal_before_admission_writes_terminal_trace(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    (repo / "hello.py").write_text("tracked_edit = 1\n")  # dirty worktree
    manager, registry = _make_rebuild_manager(repo_info, commit)
    _seed_previous_successful_trace(manager, repo_info)

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "refused"
    assert result.code == RepositoryReadinessState.STALE_COMMIT.value
    trace = _read_trace(repo_info)
    assert trace["status"] == "completed"
    assert trace["stage"] == "force_full_refused"
    assert trace["result_code"] == RepositoryReadinessState.STALE_COMMIT.value
    for inherited in _PREVIOUS_RUN_FIELDS:
        assert inherited not in trace


def test_force_full_exception_before_admission_interrupts_fresh_trace(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)
    _seed_previous_successful_trace(manager, repo_info)
    registry.update_git_state.side_effect = RuntimeError("synthetic registry failure")

    with pytest.raises(RuntimeError, match="synthetic registry failure"):
        manager.sync_repository_index(repo_info.repository_id, force_full=True)

    trace = _read_trace(repo_info)
    assert trace["status"] == "interrupted"
    assert trace["stage"] == "force_full_started"
    # The interrupted closeout copies these keys from the fresh trace (as None).
    for inherited in ("lexical_stage", *_PREVIOUS_RUN_FIELDS):
        assert trace.get(inherited) is None


@pytest.mark.parametrize("fence", ["registration", "auto_sync"])
def test_stale_force_full_job_leaves_the_current_registration_trace(tmp_path, fence):
    """#140 re-review: a queued job of an old registration must not touch the new trace."""
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.registration_id = "replacement-registration"
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)
    _seed_previous_successful_trace(manager, repo_info)
    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    before = trace_path.read_bytes()
    if fence == "registration":
        kwargs = {"expected_registration_id": "stale-registration"}
    else:
        repo_info.auto_sync = False
        kwargs = {"expected_registration_id": "replacement-registration"}

    result = manager.sync_repository_index(
        repo_info.repository_id, force_full=True, require_auto_sync=True, **kwargs
    )

    assert result.action == "refused"
    assert trace_path.read_bytes() == before
    registry.begin_generation_mutation.assert_not_called()


def test_force_full_closeout_skips_a_trace_another_registration_started(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.registration_id = "this-registration"
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, registry = _make_rebuild_manager(repo_info, commit)
    manager._run_git = MagicMock(side_effect=subprocess.TimeoutExpired(["git"], 300))
    git_state = registry.update_git_state.return_value

    def another_registration_starts(_repo_id):
        manager._start_force_full_exit_trace(
            repo_info, {"status": "running", "registration_id": "other-registration"}
        )
        return git_state

    registry.update_git_state.side_effect = another_registration_starts

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "failed"
    trace = _read_trace(repo_info)
    assert trace["registration_id"] == "other-registration"
    assert trace["status"] == "running"


def test_force_full_snapshot_heartbeats_reach_the_trace(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"
    _seed_index(repo_info.index_path, repo, "old.py")
    manager, _registry = _make_rebuild_manager(repo_info, commit)

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "full_index", result.error
    trace = json.loads(
        (Path(repo_info.index_location) / "force_full_exit_trace.json").read_text("utf-8")
    )
    assert trace["snapshot_blobs_done"] == trace["snapshot_blobs_total"] == 1
    assert trace["snapshot_pages_done"] == trace["snapshot_pages_total"] > 0
    assert trace["last_progress_at"]


def test_snapshot_heartbeat_is_throttled(tmp_path, monkeypatch):
    from mcp_server.storage import git_index_manager

    now = [0.0]
    monkeypatch.setattr(git_index_manager, "_monotonic", lambda: now[0])
    manager = _make_manager(MagicMock())
    writes = []
    manager._write_force_full_exit_trace = lambda _info, update: writes.append(update)
    heartbeat = manager._make_snapshot_heartbeat(
        object(), stage="snapshot_generation", unit="pages"
    )

    for tick, done in ((0.0, 1), (1.0, 2), (4.9, 3), (5.0, 4), (9.0, 5), (10.0, 6), (11.0, 10)):
        now[0] = tick
        heartbeat(done, 10)

    # Throttled to one write per 5 s, except that completion is always recorded.
    assert [write["snapshot_pages_done"] for write in writes] == [1, 4, 6, 10]
    assert {write["stage"] for write in writes} == {"snapshot_generation"}
    assert all(write["status"] == "running" for write in writes)


def test_staged_rebuild_refuses_wrong_branch_without_mutation(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    subprocess.run(["git", "checkout", "-qb", "feature"], cwd=repo, check=True)
    repo_info = _make_repo_info(repo, commit)
    repo_info.current_branch = "feature"
    _seed_index(repo_info.index_path, repo, "old.py")
    original = repo_info.index_path.read_bytes()
    manager, registry = _make_rebuild_manager(repo_info, commit)
    registry.update_git_state.return_value = {"commit": commit, "branch": "feature"}

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "refused"
    assert result.code == "wrong_branch"
    assert repo_info.index_path.read_bytes() == original
    registry.update_indexed_commit.assert_not_called()


def test_staged_rebuild_requires_pending_marker_before_replacement(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    _seed_index(repo_info.index_path, repo, "old.py")
    original = repo_info.index_path.read_bytes()
    manager, registry = _make_rebuild_manager(repo_info, commit)
    registry.begin_generation_mutation.side_effect = OSError("injected pending fence failure")

    result = manager.rebuild_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    assert repo_info.index_path.read_bytes() == original
    registry.update_indexed_commit.assert_not_called()


def test_rebuild_repository_index_serializes_same_repo(tmp_path):
    manager = GitAwareIndexManager(MagicMock(), MagicMock())
    manager.registry.get_repository.return_value.path = tmp_path
    concurrent = 0
    max_concurrent = 0
    counter_lock = threading.Lock()

    def rebuild(_repo_id, *, full_reason):
        nonlocal concurrent, max_concurrent
        with counter_lock:
            concurrent += 1
            max_concurrent = max(max_concurrent, concurrent)
        time.sleep(0.05)
        with counter_lock:
            concurrent -= 1
        return IndexSyncResult(action="full_index", commit="commit")

    manager._rebuild_repository_index_locked = rebuild
    threads = [
        threading.Thread(target=manager.rebuild_repository_index, args=("same-repo",))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)

    assert max_concurrent == 1


# ---------------------------------------------------------------------------
# SL-3.1b: Integration — branch-switch yields wrong_branch
# ---------------------------------------------------------------------------


def test_branch_switch_yields_wrong_branch(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)

    repo_info = _make_repo_info(repo, commit)
    # Simulate switching to feature branch
    subprocess.run(
        ["git", "checkout", "-b", "feature/noise"], cwd=repo, check=True, capture_output=True
    )
    (repo / "hello.py").write_text("print('changed')\n")

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    feature_commit = _get_head_commit(repo)
    registry.update_git_state.return_value = {
        "commit": feature_commit,
        "branch": "feature/noise",
    }

    manager = _make_manager(registry)
    manager._full_index = MagicMock(return_value=0)
    manager._incremental_index_update = MagicMock()

    manager._has_remote_artifact = MagicMock()
    manager._download_commit_index = MagicMock()
    manager.on_branch_drift = MagicMock()

    result = manager.sync_repository_index("test-repo-id")

    assert result.action == "wrong_branch", f"Expected wrong_branch, got {result.action!r}"
    assert result.code == "wrong_branch"
    assert result.readiness is not None
    assert result.readiness["state"] == "wrong_branch"
    assert manager._full_index.call_count == 0, "_full_index should not be called on branch switch"
    assert (
        manager._incremental_index_update.call_count == 0
    ), "_incremental_index_update should not be called on branch switch"
    manager._has_remote_artifact.assert_not_called()
    manager._download_commit_index.assert_not_called()
    registry.update_indexed_commit.assert_not_called()
    manager.on_branch_drift.assert_not_called()


# ---------------------------------------------------------------------------
# SL-3.1c: Integration — same-branch advance still triggers incremental
# ---------------------------------------------------------------------------


def test_same_branch_advance_triggers_incremental(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)

    repo_info = _make_repo_info(repo, old_commit)
    _seed_index(repo_info.index_path, repo, "hello.py")

    # Make a new commit on main
    (repo / "hello.py").write_text("print('updated')\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "update"], cwd=repo, check=True, capture_output=True)
    new_commit = _get_head_commit(repo)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": new_commit, "branch": "main"}
    registry.update_indexed_commit.return_value = True

    manager = _make_manager(registry)
    manager._full_index = MagicMock(return_value=0)
    manager._should_full_reindex = MagicMock(return_value=False)

    from mcp_server.storage.git_index_manager import UpdateResult

    incremental_mock = MagicMock(return_value=UpdateResult(indexed=1))
    manager._incremental_index_update = incremental_mock

    manager.sync_repository_index("test-repo-id")

    assert (
        incremental_mock.call_count == 1
    ), f"_incremental_index_update should be called once; got {incremental_mock.call_count}"


def test_incremental_update_uses_same_ctx_for_all_dispatcher_mutations(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.index_path.touch()
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    (repo / "added.py").write_text("print('added')\n")
    (repo / "renamed.py").write_text("print('renamed')\n")

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    dispatcher = CtxSignatureDispatcher()
    manager = GitAwareIndexManager(registry, dispatcher)

    result = manager._incremental_index_update(
        repo_info.repository_id,
        ctx,
        ChangeSet(
            added=["added.py"],
            modified=[],
            deleted=["deleted.py"],
            renamed=[("old.py", "renamed.py")],
        ),
    )

    assert result.clean
    assert [call[0] for call in dispatcher.calls] == ["remove", "move", "index"]
    assert all(call[1] is ctx for call in dispatcher.calls)


def test_incremental_update_skipped_required_index_is_not_clean(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.index_path.touch()
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    changed_file = repo / "hello.py"

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    dispatcher = CtxSignatureDispatcher(
        index_results={changed_file: IndexResultStatus.SKIPPED_UNCHANGED}
    )
    manager = GitAwareIndexManager(registry, dispatcher)

    result = manager._incremental_index_update(
        repo_info.repository_id,
        ctx,
        ChangeSet(added=[], modified=["hello.py"], deleted=[], renamed=[]),
    )

    assert not result.clean
    assert result.indexed == 0
    assert result.skipped == 1
    assert any("hello.py" in error for error in result.errors)


def test_sync_repository_index_persists_partial_index_failure(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, old_commit)
    repo_info.index_path.touch()

    (repo / "hello.py").write_text("print('updated')\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "update"], cwd=repo, check=True, capture_output=True)
    new_commit = _get_head_commit(repo)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": new_commit, "branch": "main"}

    manager = _make_manager(registry)
    manager._should_full_reindex = MagicMock(return_value=False)
    manager._incremental_index_update = MagicMock(
        return_value=UpdateResult(skipped=1, errors=["required mutation skipped"])
    )

    result = manager.sync_repository_index("test-repo-id")

    assert result.action == "failed"
    registry.begin_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )
    registry.fail_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        error=ANY,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )


def test_full_index_without_durable_rows_does_not_advance_commit(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    repo_info.index_path.touch()

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}

    manager = _make_manager(registry)
    manager._resolve_ctx = MagicMock(
        return_value=_make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    )
    manager._full_index = MagicMock(return_value=UpdateResult(indexed=1))

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "failed"
    assert result.error.startswith("Staged rebuild failed (StagedRebuildError: ")
    registry.begin_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )
    registry.fail_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        error=ANY,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )
    registry.update_indexed_commit.assert_not_called()


def test_incremental_missing_rename_destination_is_clean_only_after_delete_success(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.index_path.touch()
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    dispatcher = CtxSignatureDispatcher()
    manager = GitAwareIndexManager(registry, dispatcher)

    result = manager._incremental_index_update(
        repo_info.repository_id,
        ctx,
        ChangeSet(added=[], modified=[], deleted=[], renamed=[("old.py", "new.py")]),
    )

    assert result.clean
    assert result.deleted == 1
    assert result.moved == 0


def test_incremental_missing_rename_destination_not_clean_when_delete_not_found(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.index_path.touch()
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    old_full = repo / "old.py"

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    dispatcher = CtxSignatureDispatcher(remove_results={old_full: IndexResultStatus.NOT_FOUND})
    manager = GitAwareIndexManager(registry, dispatcher)

    result = manager._incremental_index_update(
        repo_info.repository_id,
        ctx,
        ChangeSet(added=[], modified=[], deleted=[], renamed=[("old.py", "new.py")]),
    )

    assert not result.clean
    assert result.deleted == 0
    assert result.failed == 1


def test_skipped_required_incremental_result_does_not_advance_commit(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, old_commit)
    repo_info.index_path.touch()

    changed_file = repo / "hello.py"
    changed_file.write_text("print('updated')\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "update"], cwd=repo, check=True, capture_output=True)
    new_commit = _get_head_commit(repo)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": new_commit, "branch": "main"}

    manager = GitAwareIndexManager(
        registry,
        CtxSignatureDispatcher(index_results={changed_file: IndexResultStatus.SKIPPED_UNCHANGED}),
    )
    manager._get_changed_files = MagicMock(
        return_value=ChangeSet(added=[], modified=["hello.py"], deleted=[], renamed=[])
    )
    manager._should_full_reindex = MagicMock(return_value=False)

    result = manager.sync_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    registry.update_indexed_commit.assert_not_called()


def test_missing_index_does_not_incremental_dry_run_or_advance_commit(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, old_commit)
    repo_info.index_path.unlink(missing_ok=True)

    (repo / "hello.py").write_text("print('updated')\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "update"], cwd=repo, check=True, capture_output=True)
    new_commit = _get_head_commit(repo)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": new_commit, "branch": "main"}
    registry.update_indexed_commit.return_value = True

    manager = GitAwareIndexManager(registry, CtxSignatureDispatcher())
    manager._get_changed_files = MagicMock(
        return_value=ChangeSet(added=[], modified=["hello.py"], deleted=[], renamed=[])
    )
    manager._should_full_reindex = MagicMock(return_value=False)
    manager._incremental_index_update = MagicMock(wraps=manager._incremental_index_update)
    full_result = UpdateResult(indexed=1)
    manager._full_index = MagicMock(return_value=full_result)

    result = manager.sync_repository_index(repo_info.repository_id)

    assert manager._incremental_index_update.call_count == 0
    assert manager._full_index.call_count == 1
    assert result.action in {"full_index", "failed"}
    assert result.action != "incremental_update"


def test_incremental_partial_failure_does_not_advance_commit(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, old_commit)
    repo_info.index_path.touch()

    failing_file = repo / "hello.py"
    failing_file.write_text("print('updated')\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "update"], cwd=repo, check=True, capture_output=True)
    new_commit = _get_head_commit(repo)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": new_commit, "branch": "main"}

    manager = GitAwareIndexManager(
        registry,
        CtxSignatureDispatcher(fail_index={failing_file}),
    )
    manager._get_changed_files = MagicMock(
        return_value=ChangeSet(added=[], modified=["hello.py"], deleted=[], renamed=[])
    )
    manager._should_full_reindex = MagicMock(return_value=False)

    result = manager.sync_repository_index(repo_info.repository_id)

    assert result.action == "failed"
    registry.update_indexed_commit.assert_not_called()


def test_clean_full_rebuild_advances_commit_only_with_durable_index(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, old_commit)
    repo_info.last_indexed_commit = None
    repo_info.index_path.touch()

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": old_commit, "branch": "main"}
    registry.update_indexed_commit.return_value = True

    manager = GitAwareIndexManager(registry, DurableFullIndexDispatcher())

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "full_index"
    registry.publish_generation.assert_called_once()
    publication = registry.publish_generation.call_args.kwargs
    assert publication["commit"] == old_commit
    assert publication["branch"] == "main"
    assert publication["index_path"] == repo_info.index_path
    assert publication["generation"] == repo_info.index_generation


def test_full_index_returns_exact_semantic_blocker_when_summaries_still_missing(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    dispatcher = MagicMock()
    dispatcher.index_directory.return_value = {
        "indexed_files": 1,
        "failed_files": 0,
        "errors": [],
        "summaries_written": 1,
        "summary_chunks_attempted": 2,
        "summary_missing_chunks": 1,
        "semantic_indexed": 0,
        "semantic_failed": 0,
        "semantic_skipped": 0,
        "semantic_blocked": 1,
        "semantic_stage": "blocked_missing_summaries",
        "semantic_error": "Missing authoritative summaries blocked strict semantic indexing",
    }

    manager = GitAwareIndexManager(registry=registry, dispatcher=dispatcher)
    result = manager._full_index(repo_info.repository_id, ctx)

    assert result.indexed == 1
    assert result.failed == 0
    assert not result.clean
    assert result.semantic is not None
    assert result.semantic["semantic_blocked"] == 1
    assert result.semantic["semantic_stage"] == "blocked_missing_summaries"
    assert result.errors == ["Missing authoritative summaries blocked strict semantic indexing"]


def test_full_index_returns_exact_semantic_blocker_when_summary_progress_plateaus(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    dispatcher = MagicMock()
    dispatcher.index_directory.return_value = {
        "indexed_files": 1,
        "failed_files": 0,
        "errors": [],
        "summaries_written": 12,
        "summary_chunks_attempted": 12,
        "summary_missing_chunks": 4,
        "summary_passes": 3,
        "semantic_indexed": 0,
        "semantic_failed": 0,
        "semantic_skipped": 0,
        "semantic_blocked": 1,
        "semantic_stage": "blocked_summary_plateau",
        "semantic_error": "Summary generation plateaued before strict semantic indexing could start",
    }

    manager = GitAwareIndexManager(registry=registry, dispatcher=dispatcher)
    result = manager._full_index(repo_info.repository_id, ctx)

    assert result.indexed == 1
    assert not result.clean
    assert result.semantic is not None
    assert result.semantic["summary_passes"] == 3
    assert result.semantic["semantic_stage"] == "blocked_summary_plateau"
    assert result.errors == [
        "Summary generation plateaued before strict semantic indexing could start"
    ]


def test_full_index_preserves_exact_summary_call_timeout_details(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    dispatcher = MagicMock()
    dispatcher.index_directory.return_value = {
        "indexed_files": 1,
        "failed_files": 0,
        "errors": [],
        "summaries_written": 0,
        "summary_chunks_attempted": 1,
        "summary_missing_chunks": 4,
        "summary_passes": 0,
        "summary_remaining_chunks": 4,
        "summary_scope_drained": False,
        "summary_call_timed_out": True,
        "summary_call_file_path": str(repo / "README.md"),
        "summary_call_chunk_ids": ["chunk-1"],
        "summary_call_timeout_seconds": 30.0,
        "semantic_indexed": 0,
        "semantic_failed": 0,
        "semantic_skipped": 0,
        "semantic_blocked": 1,
        "semantic_stage": "blocked_summary_call_timeout",
        "semantic_error": (
            "Authoritative summary call timed out after 30 seconds before any summary was "
            f"written for {repo / 'README.md'}; 4 chunks still require summaries"
        ),
    }

    manager = GitAwareIndexManager(registry=registry, dispatcher=dispatcher)
    result = manager._full_index(repo_info.repository_id, ctx)

    assert not result.clean
    assert result.semantic is not None
    assert result.semantic["summary_call_timed_out"] is True
    assert result.semantic["summary_call_file_path"] == str(repo / "README.md")
    assert result.semantic["summary_call_chunk_ids"] == ["chunk-1"]
    assert result.semantic["summary_call_timeout_seconds"] == 30.0
    assert result.semantic["semantic_stage"] == "blocked_summary_call_timeout"


def test_force_full_timeout_fences_active_runtime_and_preserves_exact_blocker(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    index_base = Path(repo_info.index_location)
    index_base.mkdir(parents=True, exist_ok=True)

    active_store = SQLiteStore(str(repo_info.index_path))
    repo_row = active_store.ensure_repository_row(repo, name="test-repo")
    active_store.store_file(repo_row, path=repo / "hello.py", relative_path="hello.py")
    active_store.close()
    semantic_qdrant = index_base / "semantic_qdrant"
    semantic_qdrant.mkdir(parents=True, exist_ok=True)
    (semantic_qdrant / "marker.txt").write_text("original", encoding="utf-8")

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}

    manager = _make_manager(registry)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    manager._resolve_ctx = MagicMock(return_value=ctx)

    def _mutating_full_index(_repo_id, active_ctx):
        assert active_ctx.staging
        assert Path(active_ctx.sqlite_store.db_path) != repo_info.index_path
        mutated_store = active_ctx.sqlite_store
        mutated_repo_row = mutated_store.ensure_repository_row(repo, name="test-repo")
        mutated_store.store_file(
            mutated_repo_row,
            path=repo / "extra.py",
            relative_path="extra.py",
        )
        staged_vectors = Path(active_ctx.sqlite_store.db_path).with_suffix(".semantic")
        staged_vectors.mkdir()
        (staged_vectors / "marker.txt").write_text("mutated", encoding="utf-8")
        return UpdateResult(
            indexed=2,
            errors=[
                "Authoritative summary call timed out after 30 seconds before any summary was "
                f"written for {repo / 'README.md'}; 4 chunks still require summaries"
            ],
            semantic={
                "summaries_written": 0,
                "summary_chunks_attempted": 1,
                "summary_missing_chunks": 4,
                "summary_passes": 0,
                "summary_remaining_chunks": 4,
                "summary_scope_drained": False,
                "summary_call_timed_out": True,
                "summary_call_file_path": str(repo / "README.md"),
                "summary_call_chunk_ids": ["chunk-1"],
                "summary_call_timeout_seconds": 30.0,
                "semantic_indexed": 0,
                "semantic_failed": 0,
                "semantic_skipped": 0,
                "semantic_blocked": 1,
                "semantic_stage": "blocked_summary_call_timeout",
            },
        )

    manager._full_index = MagicMock(side_effect=_mutating_full_index)

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "failed"
    assert result.error.startswith("Staged rebuild failed (StagedRebuildError: ")
    assert "runtime restored via" not in result.error
    assert result.semantic is not None
    assert result.semantic["summary_call_timed_out"] is True
    assert result.semantic["semantic_stage"] == "blocked_summary_call_timeout"
    restored_store = SQLiteStore(str(repo_info.index_path))
    with restored_store._get_connection() as conn:
        files_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        file_paths = {row[0] for row in conn.execute("SELECT relative_path FROM files").fetchall()}
        semantic_points = conn.execute("SELECT COUNT(*) FROM semantic_points").fetchone()[0]
    restored_store.close()
    assert files_count == 1
    assert file_paths == {"hello.py"}
    assert semantic_points == 0
    assert (semantic_qdrant / "marker.txt").read_text(encoding="utf-8") == "original"
    registry.update_indexed_commit.assert_not_called()
    registry.fail_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        error=ANY,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )


def test_force_full_storage_closeout_fences_runtime_and_preserves_exact_blocker(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    index_base = Path(repo_info.index_location)
    index_base.mkdir(parents=True, exist_ok=True)
    semantic_qdrant = index_base / "semantic_qdrant"
    semantic_qdrant.mkdir(parents=True)
    (semantic_qdrant / "marker.txt").write_text("original", encoding="utf-8")

    base_store = SQLiteStore(str(repo_info.index_path))
    base_repo_row = base_store.ensure_repository_row(repo, name="test-repo")
    base_store.store_file(
        base_repo_row,
        path=repo / "hello.py",
        relative_path="hello.py",
    )
    base_store.close()

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}

    manager = GitAwareIndexManager(registry=registry, dispatcher=MagicMock())
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    manager._resolve_ctx = MagicMock(return_value=ctx)

    def _mutating_full_index(_repo_id, active_ctx):
        assert active_ctx.staging
        assert Path(active_ctx.sqlite_store.db_path) != repo_info.index_path
        mutated_store = active_ctx.sqlite_store
        mutated_repo_row = mutated_store.ensure_repository_row(repo, name="test-repo")
        mutated_store.store_file(
            mutated_repo_row,
            path=repo / "extra.py",
            relative_path="extra.py",
        )
        staged_vectors = Path(active_ctx.sqlite_store.db_path).with_suffix(".semantic")
        staged_vectors.mkdir()
        (staged_vectors / "marker.txt").write_text("mutated", encoding="utf-8")
        return UpdateResult(
            indexed=2,
            failed=1,
            errors=["disk I/O error"],
            semantic={
                "summaries_written": 0,
                "summary_chunks_attempted": 0,
                "summary_missing_chunks": 0,
                "summary_passes": 0,
                "summary_remaining_chunks": 0,
                "summary_scope_drained": True,
                "summary_call_timed_out": False,
                "semantic_indexed": 0,
                "semantic_failed": 0,
                "semantic_skipped": 0,
                "semantic_blocked": 1,
                "semantic_stage": "blocked_storage_error",
                "semantic_error": "disk I/O error",
                "semantic_blocker": {
                    "code": "storage_closeout",
                    "message": "disk I/O error",
                },
                "storage_failure_family": "sqlite_operational",
                "storage_failure_reason": "disk_io_error",
                "storage_failure_message": "disk I/O error",
                "storage_diagnostics": {
                    "status": "degraded",
                    "journal_mode": "WAL",
                    "readonly": True,
                },
            },
        )

    manager._full_index = MagicMock(side_effect=_mutating_full_index)

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert result.action == "failed"
    assert result.error.startswith("Staged rebuild failed (StagedRebuildError: ")
    assert "runtime restored via" not in result.error
    assert result.semantic is not None
    assert result.semantic["storage_failure_reason"] == "disk_io_error"
    assert trace["stage"] == "force_full_failed"
    assert trace["stage_family"] == "final_closeout"
    assert trace["blocker_source"] == "storage_closeout"
    assert trace["storage_failure_family"] == "sqlite_operational"
    assert trace["storage_failure_reason"] == "disk_io_error"
    assert trace["runtime_restore_performed"] is False
    restored_store = SQLiteStore(str(repo_info.index_path))
    with restored_store._get_connection() as conn:
        files_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        file_paths = {row[0] for row in conn.execute("SELECT relative_path FROM files").fetchall()}
        semantic_points = conn.execute("SELECT COUNT(*) FROM semantic_points").fetchone()[0]
    restored_store.close()
    assert files_count == 1
    assert file_paths == {"hello.py"}
    assert semantic_points == 0
    assert (semantic_qdrant / "marker.txt").read_text(encoding="utf-8") == "original"
    registry.update_indexed_commit.assert_not_called()
    registry.fail_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        error=ANY,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )


def test_full_index_preserves_bounded_summary_continuation_details(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    dispatcher = MagicMock()
    dispatcher.index_directory.return_value = {
        "indexed_files": 2,
        "failed_files": 0,
        "errors": [],
        "summaries_written": 8,
        "summary_chunks_attempted": 8,
        "summary_missing_chunks": 17,
        "summary_passes": 8,
        "summary_remaining_chunks": 17,
        "summary_scope_drained": False,
        "summary_continuation_required": True,
        "semantic_indexed": 0,
        "semantic_failed": 0,
        "semantic_skipped": 0,
        "semantic_blocked": 2,
        "semantic_stage": "blocked_missing_summaries",
        "semantic_error": (
            "Missing authoritative summaries blocked strict semantic indexing "
            "after 8 bounded summary passes; 17 chunks still require summaries"
        ),
    }

    manager = GitAwareIndexManager(registry=registry, dispatcher=dispatcher)
    result = manager._full_index(repo_info.repository_id, ctx)

    assert result.indexed == 2
    assert not result.clean
    assert result.semantic is not None
    assert result.semantic["summary_passes"] == 8
    assert result.semantic["summary_remaining_chunks"] == 17
    assert result.semantic["summary_scope_drained"] is False
    assert result.semantic["summary_continuation_required"] is True
    assert result.errors == [
        "Missing authoritative summaries blocked strict semantic indexing after "
        "8 bounded summary passes; 17 chunks still require summaries"
    ]


def test_full_index_returns_exact_low_level_blocker_when_lexical_stage_times_out(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    dispatcher = MagicMock()
    dispatcher.index_directory.return_value = {
        "indexed_files": 0,
        "failed_files": 1,
        "errors": [],
        "lexical_stage": "blocked_file_timeout",
        "lexical_files_attempted": 1,
        "lexical_files_completed": 0,
        "last_progress_path": None,
        "in_flight_path": str(repo / "hello.py"),
        "semantic_stage": "not_run",
        "low_level_blocker": {
            "code": "lexical_file_timeout",
            "message": "Lexical indexing timed out while processing hello.py",
        },
        "storage_diagnostics": {
            "journal_mode": "WAL",
            "busy_timeout_ms": 5000,
        },
    }

    manager = GitAwareIndexManager(registry=registry, dispatcher=dispatcher)
    result = manager._full_index(repo_info.repository_id, ctx)

    assert result.indexed == 0
    assert not result.clean
    assert result.low_level is not None
    assert result.low_level["lexical_stage"] == "blocked_file_timeout"
    assert result.low_level["low_level_blocker"]["code"] == "lexical_file_timeout"
    assert result.errors == ["Lexical indexing timed out while processing hello.py"]


def test_full_index_preserves_semantic_ready_stats_when_force_full_rebuild_succeeds(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    dispatcher = MagicMock()
    dispatcher.index_directory.return_value = {
        "indexed_files": 2,
        "failed_files": 0,
        "errors": [],
        "summaries_written": 8,
        "summary_chunks_attempted": 8,
        "summary_missing_chunks": 0,
        "semantic_indexed": 2,
        "semantic_failed": 0,
        "semantic_skipped": 0,
        "semantic_blocked": 0,
        "semantic_stage": "indexed",
        "semantic_error": None,
    }

    manager = GitAwareIndexManager(registry=registry, dispatcher=dispatcher)
    result = manager._full_index(repo_info.repository_id, ctx)

    assert result.indexed == 2
    assert result.failed == 0
    assert result.clean
    assert result.semantic is not None
    assert result.semantic["summaries_written"] == 8
    assert result.semantic["summary_chunks_attempted"] == 8
    assert result.semantic["summary_missing_chunks"] == 0
    assert result.semantic["semantic_indexed"] == 2
    assert result.semantic["semantic_blocked"] == 0
    assert result.semantic["semantic_stage"] == "indexed"


@pytest.mark.parametrize(
    ("last_progress_filename", "file_count"),
    [
        pytest.param("CHANGELOG.md", 2, id="changelog_repair"),
        pytest.param("ROADMAP.md", 2, id="roadmap_repair"),
        pytest.param("FINAL_COMPREHENSIVE_MCP_ANALYSIS.md", 2, id="final_analysis_repair"),
        pytest.param("AGENTS.md", 2, id="agents_repair"),
        pytest.param("README.md", 3, id="readme_repair"),
    ],
)
def test_full_index_carries_forward_downstream_blocker_after_repair(
    tmp_path, last_progress_filename, file_count
):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    dispatcher = MagicMock()
    dispatcher.index_directory.return_value = {
        "indexed_files": file_count,
        "failed_files": 0,
        "errors": [],
        "lexical_stage": "completed",
        "lexical_files_attempted": file_count,
        "lexical_files_completed": file_count,
        "last_progress_path": str(repo / last_progress_filename),
        "in_flight_path": None,
        "summaries_written": 0,
        "summary_chunks_attempted": file_count,
        "summary_missing_chunks": file_count,
        "semantic_indexed": 0,
        "semantic_failed": 0,
        "semantic_skipped": 0,
        "semantic_blocked": 1,
        "semantic_stage": "blocked_missing_summaries",
        "semantic_error": "Missing authoritative summaries blocked strict semantic indexing",
    }

    manager = GitAwareIndexManager(registry=registry, dispatcher=dispatcher)
    result = manager._full_index(repo_info.repository_id, ctx)

    assert result.indexed == file_count
    assert not result.clean
    assert result.low_level is None
    assert result.semantic is not None
    assert result.semantic["semantic_stage"] == "blocked_missing_summaries"
    assert result.errors == ["Missing authoritative summaries blocked strict semantic indexing"]


def test_force_full_sync_does_not_advance_commit_when_semantic_stage_is_blocked(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, old_commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": old_commit, "branch": "main"}

    manager = GitAwareIndexManager(registry=registry, dispatcher=MagicMock())
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)
    manager._full_index = MagicMock(
        return_value=UpdateResult(
            indexed=1,
            failed=0,
            errors=["Summary generation plateaued before strict semantic indexing could start"],
            semantic={
                "summary_passes": 3,
                "summaries_written": 12,
                "summary_chunks_attempted": 12,
                "summary_missing_chunks": 4,
                "semantic_indexed": 0,
                "semantic_failed": 0,
                "semantic_skipped": 0,
                "semantic_blocked": 1,
                "semantic_stage": "blocked_summary_plateau",
                "semantic_error": "Summary generation plateaued before strict semantic indexing could start",
            },
        )
    )

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "failed"
    assert result.error.startswith("Staged rebuild failed (StagedRebuildError: ")
    assert result.semantic["semantic_stage"] == "blocked_summary_plateau"
    registry.begin_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )
    registry.fail_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        error=ANY,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )
    registry.update_indexed_commit.assert_not_called()


def test_force_full_sync_preserves_exact_summary_call_timeout_blocker(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, old_commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": old_commit, "branch": "main"}

    manager = GitAwareIndexManager(registry=registry, dispatcher=MagicMock())
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)
    manager._full_index = MagicMock(
        return_value=UpdateResult(
            indexed=1,
            failed=0,
            errors=[
                "Authoritative summary call timed out after 30 seconds before any summary was "
                f"written for {repo / 'README.md'}; 4 chunks still require summaries"
            ],
            semantic={
                "summary_passes": 0,
                "summaries_written": 0,
                "summary_chunks_attempted": 1,
                "summary_missing_chunks": 4,
                "summary_remaining_chunks": 4,
                "summary_scope_drained": False,
                "summary_call_timed_out": True,
                "summary_call_file_path": str(repo / "README.md"),
                "summary_call_chunk_ids": ["chunk-1"],
                "summary_call_timeout_seconds": 30.0,
                "semantic_indexed": 0,
                "semantic_failed": 0,
                "semantic_skipped": 0,
                "semantic_blocked": 1,
                "semantic_stage": "blocked_summary_call_timeout",
                "semantic_error": (
                    "Authoritative summary call timed out after 30 seconds before any summary "
                    f"was written for {repo / 'README.md'}; 4 chunks still require summaries"
                ),
            },
        )
    )

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "failed"
    assert result.semantic is not None
    assert result.semantic["summary_call_timed_out"] is True
    assert result.semantic["summary_call_file_path"] == str(repo / "README.md")
    assert result.semantic["summary_call_chunk_ids"] == ["chunk-1"]
    assert result.semantic["summary_call_timeout_seconds"] == 30.0
    registry.begin_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )
    registry.fail_generation_mutation.assert_called_once_with(
        repo_info.repository_id,
        error=ANY,
        expected_registration_id=repo_info.registration_id,
        expected_generation=repo_info.index_generation,
    )


def test_force_full_sync_preserves_durable_exit_trace_on_interrupt(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"
    repo_info.index_path.touch()

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}

    manager = _make_manager(registry)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)

    def _interrupting_full_index(repo_id, _ctx):
        manager._write_force_full_exit_trace(
            repo_info,
            {
                "status": "interrupted",
                "stage": "blocked_summary_call_timeout",
                "stage_family": "semantic_closeout",
                "current_commit": commit,
                "indexed_commit_before": "older-indexed-commit",
                "last_progress_path": str(repo / "README.md"),
                "in_flight_path": str(repo / "README.md"),
                "summary_call_timed_out": True,
                "summary_call_file_path": str(repo / "README.md"),
                "summary_call_chunk_ids": ["chunk-1"],
                "summary_call_timeout_seconds": 30.0,
                "blocker_source": "summary_call_shutdown",
            },
        )
        raise KeyboardInterrupt("synthetic interrupt")

    manager._full_index = MagicMock(side_effect=_interrupting_full_index)

    try:
        manager.sync_repository_index(repo_info.repository_id, force_full=True)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("Expected synthetic KeyboardInterrupt")

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["status"] == "interrupted"
    assert trace["stage"] == "blocked_summary_call_timeout"
    assert trace["stage_family"] == "semantic_closeout"
    assert trace["current_commit"] == commit
    assert trace["indexed_commit_before"] == "older-indexed-commit"
    assert trace["summary_call_timed_out"] is True
    assert trace["blocker_source"] == "summary_call_shutdown"
    registry.update_indexed_commit.assert_not_called()


def test_force_full_sync_terminalizes_running_trace_when_later_test_pair_crashes(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"
    repo_info.index_path.touch()

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}

    manager = _make_manager(registry)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)

    prior_file = repo / "tests" / "test_deployment_runbook_shape.py"
    blocked_file = repo / "tests" / "test_reindex_resume.py"

    def _crashing_full_index(repo_id, _ctx, progress_callback=None):
        assert progress_callback is not None
        progress_callback(
            {
                "stage": "lexical_walking",
                "stage_family": "lexical",
                "blocker_source": "lexical_mutation",
                "lexical_stage": "walking",
                "semantic_stage": "not_run",
                "last_progress_path": str(prior_file),
                "in_flight_path": str(blocked_file),
                "summary_call_timed_out": False,
                "summary_call_file_path": None,
                "summary_call_chunk_ids": [],
                "summary_call_timeout_seconds": None,
            }
        )
        raise RuntimeError("synthetic crash after later lexical pair")

    manager._full_index = MagicMock(side_effect=_crashing_full_index)

    with pytest.raises(RuntimeError, match="synthetic crash after later lexical pair"):
        manager.sync_repository_index(repo_info.repository_id, force_full=True)

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["status"] == "interrupted"
    assert trace["stage"] == "lexical_walking"
    assert trace["stage_family"] == "lexical"
    assert trace["current_commit"] == commit
    assert trace["indexed_commit_before"] == "older-indexed-commit"
    assert trace["last_progress_path"] == str(prior_file)
    assert trace["in_flight_path"] == str(blocked_file)
    assert trace["blocker_source"] == "lexical_mutation"
    assert ".devcontainer/devcontainer.json" not in (trace.get("last_progress_path") or "")
    assert "scripts/quick_mcp_vs_native_validation.py" not in (
        trace.get("last_progress_path") or ""
    )
    assert "tests/test_artifact_publish_race.py" not in (trace.get("last_progress_path") or "")
    registry.update_indexed_commit.assert_not_called()


def test_force_full_sync_marks_durable_exit_trace_completed_on_clean_closeout(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = None
    repo_info.index_path.touch()

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}
    registry.update_indexed_commit.return_value = True

    manager = _make_manager(registry)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)
    manager._full_index = MagicMock(
        return_value=UpdateResult(
            indexed=1,
            semantic={
                "semantic_stage": "indexed",
            },
        )
    )

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert result.action == "full_index"
    assert trace["status"] == "completed"
    assert trace["stage"] == "force_full_completed"
    assert trace["stage_family"] == "final_closeout"
    assert trace["current_commit"] == commit
    assert trace["indexed_commit_before"] is None
    registry.publish_generation.assert_called_once()
    publication = registry.publish_generation.call_args.kwargs
    assert publication["commit"] == commit
    assert publication["branch"] == "main"
    assert publication["generation"] == repo_info.index_generation


def test_force_full_progress_callback_persists_fresh_in_flight_snapshot(tmp_path):
    repo = _make_plain_repo(tmp_path)
    commit = _FIXED_PROGRESS_COMMIT
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"

    manager = GitAwareIndexManager(registry=MagicMock(), dispatcher=MagicMock())
    callback = manager._make_force_full_progress_callback(
        repo_info=repo_info,
        current_commit=commit,
        indexed_commit_before=repo_info.last_indexed_commit,
    )

    callback(
        {
            "stage": "lexical_walking",
            "stage_family": "lexical",
            "blocker_source": "lexical_mutation",
            "lexical_stage": "walking",
            "semantic_stage": "not_run",
            "last_progress_path": str(repo / "ai_docs" / "pytest_overview.md"),
            "in_flight_path": str(repo / "docs" / "status" / "SEMANTIC_DOGFOOD_REBUILD.md"),
            "summary_call_timed_out": False,
            "summary_call_file_path": None,
            "summary_call_chunk_ids": [],
            "summary_call_timeout_seconds": None,
        }
    )

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["status"] == "running"
    assert trace["stage"] == "lexical_walking"
    assert trace["stage_family"] == "lexical"
    assert trace["current_commit"] == commit
    assert trace["indexed_commit_before"] == "older-indexed-commit"
    assert trace["last_progress_path"] == str(repo / "ai_docs" / "pytest_overview.md")
    assert trace["in_flight_path"] == str(repo / "docs" / "status" / "SEMANTIC_DOGFOOD_REBUILD.md")
    assert isinstance(trace["process_id"], int)
    assert trace["trace_timestamp"]


def test_force_full_progress_callback_persists_later_test_pair_snapshot(tmp_path):
    repo = _make_plain_repo(tmp_path)
    commit = _FIXED_PROGRESS_COMMIT
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"

    manager = GitAwareIndexManager(registry=MagicMock(), dispatcher=MagicMock())
    callback = manager._make_force_full_progress_callback(
        repo_info=repo_info,
        current_commit=commit,
        indexed_commit_before=repo_info.last_indexed_commit,
    )
    prior_file = repo / "tests" / "test_deployment_runbook_shape.py"
    blocked_file = repo / "tests" / "test_reindex_resume.py"

    callback(
        {
            "stage": "lexical_walking",
            "stage_family": "lexical",
            "blocker_source": "lexical_mutation",
            "lexical_stage": "walking",
            "semantic_stage": "not_run",
            "last_progress_path": str(prior_file),
            "in_flight_path": str(blocked_file),
            "summary_call_timed_out": False,
            "summary_call_file_path": None,
            "summary_call_chunk_ids": [],
            "summary_call_timeout_seconds": None,
        }
    )

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["status"] == "running"
    assert trace["stage"] == "lexical_walking"
    assert trace["stage_family"] == "lexical"
    assert trace["current_commit"] == commit
    assert trace["indexed_commit_before"] == "older-indexed-commit"
    assert trace["last_progress_path"] == str(prior_file)
    assert trace["in_flight_path"] == str(blocked_file)
    assert ".devcontainer/devcontainer.json" not in (trace.get("last_progress_path") or "")
    assert "scripts/quick_mcp_vs_native_validation.py" not in (
        trace.get("last_progress_path") or ""
    )
    assert "tests/test_artifact_publish_race.py" not in (trace.get("last_progress_path") or "")
    assert trace["trace_timestamp"]


def test_force_full_progress_callback_preserves_last_progress_path_across_semantic_handoff(
    tmp_path,
):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"

    manager = GitAwareIndexManager(registry=MagicMock(), dispatcher=MagicMock())
    callback = manager._make_force_full_progress_callback(
        repo_info=repo_info,
        current_commit=commit,
        indexed_commit_before=repo_info.last_indexed_commit,
    )
    devcontainer_path = repo / ".devcontainer" / "devcontainer.json"

    callback(
        {
            "stage": "force_full_closeout_handoff",
            "stage_family": "final_closeout",
            "blocker_source": "final_closeout",
            "lexical_stage": "completed",
            "semantic_stage": "not_run",
            "last_progress_path": str(devcontainer_path),
            "in_flight_path": None,
        }
    )
    callback(
        {
            "stage": "summary_shutdown_started",
            "stage_family": "summary_shutdown",
            "blocker_source": "summary_call_shutdown",
            "lexical_stage": "completed",
            "semantic_stage": "not_run",
            "last_progress_path": None,
            "in_flight_path": None,
        }
    )

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["stage"] == "summary_shutdown_started"
    assert trace["stage_family"] == "summary_shutdown"
    assert trace["last_progress_path"] == str(devcontainer_path)
    assert trace["in_flight_path"] is None


def test_force_full_progress_callback_preserves_later_included_path_after_ignored_tail(
    tmp_path,
):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"

    manager = GitAwareIndexManager(registry=MagicMock(), dispatcher=MagicMock())
    callback = manager._make_force_full_progress_callback(
        repo_info=repo_info,
        current_commit=commit,
        indexed_commit_before=repo_info.last_indexed_commit,
    )
    later_file = repo / "mcp_server" / "cli" / "repository_commands.py"
    ignored_tail = repo / "test_workspace" / "real_repos" / "search_scaling" / "package.json"

    callback(
        {
            "stage": "lexical_walking",
            "stage_family": "lexical",
            "blocker_source": "lexical_mutation",
            "lexical_stage": "walking",
            "semantic_stage": "not_run",
            "last_progress_path": str(later_file),
            "in_flight_path": None,
        }
    )
    callback(
        {
            "stage": "force_full_closeout_handoff",
            "stage_family": "final_closeout",
            "blocker_source": "final_closeout",
            "lexical_stage": "completed",
            "semantic_stage": "not_run",
            "last_progress_path": None,
            "in_flight_path": None,
        }
    )

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["stage"] == "force_full_closeout_handoff"
    assert trace["stage_family"] == "final_closeout"
    assert trace["last_progress_path"] == str(later_file)
    assert trace["in_flight_path"] is None
    assert str(ignored_tail) not in (trace.get("last_progress_path") or "")


# (last progress path, in-flight path) of real force-full runs, by where they were reported.
# Progress snapshots, read back through the repository status.
_REPORTED_PATH_PAIRS = [
    ("mcp_server/visualization/__init__.py", "mcp_server/visualization/quick_charts.py"),
    ("ai_docs/black_isort_overview.md", "ai_docs/sqlite_fts5_overview.md"),
    ("ai_docs/prometheus_overview.md", "ai_docs/README.md"),
    (".claude/commands/execute-lane.md", ".claude/commands/plan-phase.md"),
    ("tests/docs/test_gaclose_evidence_closeout.py", "tests/docs/test_p8_deployment_security.py"),
    ("tests/docs/test_semincr_contract.py", "tests/docs/test_gabase_ga_readiness_contract.py"),
    ("tests/docs/test_garc_rc_soak_contract.py", "tests/docs/test_garel_ga_release_contract.py"),
    (
        ".codex/phase-loop/runs/20260424T190651Z-01-garc-plan/launch.json",
        ".codex/phase-loop/runs/20260427T075236Z-05-idxsafe-repair/terminal-summary.json",
    ),
    (
        ".codex/phase-loop/runs/20260427T081107Z-08-ciflow-plan/terminal-summary.json",
        ".codex/phase-loop/runs/20260427T081107Z-08-ciflow-plan/launch.json",
    ),
    (
        ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/launch.json",
        ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/heartbeat.json",
    ),
    ("tests/docs/test_p23_doc_truth.py", "tests/docs/test_semdogfood_evidence_contract.py"),
    ("scripts/check_test_index_schema.py", "scripts/ensure_test_repos_indexed.py"),
    ("scripts/index_missing_repos_semantic.py", "scripts/identify_working_indexes.py"),
    ("scripts/utilities/prepare_index_for_upload.py", "scripts/utilities/verify_tool_usage.py"),
    ("scripts/map_repos_to_qdrant.py", "scripts/create_claude_code_aware_report.py"),
    (
        "tests/security/fixtures/mock_plugin/plugin.py",
        "tests/security/fixtures/mock_plugin/__init__.py",
    ),
    (
        "tests/security/test_route_auth_coverage.py",
        "tests/security/test_p24_sandbox_degradation.py",
    ),
    ("plans/phase-plan-v7-SEMCODEXLOOPRELAPSETAIL.md", "plans/phase-plan-v7-SEMGARELTAIL.md"),
    ("plans/phase-plan-v1-p13.md", "plans/phase-plan-v1-p3.md"),
    (
        "final_optimized_report_final_report_1750958096/final_report_data.json",
        "final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md",
    ),
    ("plans/phase-plan-v7-SEMJEDI.md", "plans/phase-plan-v1-p4.md"),
    ("docs/markdown-table-of-contents.md", "docs/SUPPORT_MATRIX.md"),
    ("tests/integration/__init__.py", "tests/integration/obs/test_obs_smoke.py"),
    ("scripts/analyze_claude_code_edits.py", "scripts/verify_mcp_retrieval.py"),
    ("scripts/run_comprehensive_query_test.py", "scripts/index_all_repos_semantic_full.py"),
    ("tests/root_tests/test_swift_plugin.py", "tests/root_tests/test_mcp_database_efficiency.py"),
    ("scripts/real_strategic_recommendations.py", "scripts/migrate_to_centralized.py"),
    ("scripts/reindex_current_repository.py", "scripts/demo_centralized_indexes.py"),
    (
        ".codex/phase-loop/runs/20260425T051448Z-01-garecut-execute/launch.json",
        ".codex/phase-loop/runs/20260425T051448Z-01-garecut-execute/heartbeat.json",
    ),
    (
        ".codex/phase-loop/runs/20260427T081704Z-09-ciflow-execute/terminal-summary.json",
        ".codex/phase-loop/runs/20260427T081704Z-09-ciflow-execute/launch.json",
    ),
    ("tests/test_p24_plugin_availability.py", "tests/test_dispatcher_extension_gating.py"),
    ("docs/architecture/P2B-known-limits.md", "docs/api/API-REFERENCE.md"),
    ("plans/phase-plan-v7-SEMPHASETAIL.md", "plans/phase-plan-v5-gagov.md"),
    ("plans/phase-plan-v7-SEMVERIFYSIMTAIL.md", "plans/phase-plan-v7-SEMAPIDOCSTAIL.md"),
    ("scripts/run_test_batch.py", "scripts/validate_mcp_comprehensive.py"),
    (".devcontainer/post_create.sh", ".devcontainer/devcontainer.json"),
]
# Runs that crashed right after a snapshot.
_CRASHED_PATH_PAIRS = [
    ("tests/root_tests/test_voyage_api.py", "tests/root_tests/run_reranking_tests.py"),
    (".devcontainer/post_create.sh", ".devcontainer/devcontainer.json"),
    ("scripts/run_test_batch.py", "scripts/validate_mcp_comprehensive.py"),
    ("tests/root_tests/test_swift_plugin.py", "tests/root_tests/test_mcp_database_efficiency.py"),
]
# Runs that ended on a file timeout.
_TIMED_OUT_PATH_PAIRS = [
    ("src/main.py", "README.md"),
    ("src/semantic_preflight.py", "docs/status/SEMANTIC_DOGFOOD_REBUILD.md"),
    ("docs/status/SEMANTIC_DOGFOOD_REBUILD.md", "ai_docs/tree_sitter_queries.md"),
    ("mcp_search_code_test_results.json", "MIGRATION_LOG.md"),
    ("docs/validation/mre2e-evidence.md", "docs/validation/secondary-tool-readiness-evidence.md"),
    ("docs/benchmarks/production_benchmark.md", "docs/status/semantic_tail.md"),
    (
        "tests/docs/test_gagov_governance_contract.py",
        "tests/docs/test_phase_loop_operator_notes.py",
    ),
    ("tests/docs/test_p8_deployment_security.py", "tests/docs/test_phase_loop_operator_notes.py"),
    ("tests/security/fixtures/mock_plugin/__init__.py", "tests/security/test_plugin_sandbox.py"),
    ("tests/docs/test_gabase_ga_readiness_contract.py", "ai_docs/qdrant.md"),
    ("tests/docs/test_garel_ga_release_contract.py", "ai_docs/qdrant.md"),
    ("plans/phase-plan-v7-SEMGARELTAIL.md", "plans/phase-plan-v6-WATCH.md"),
    ("tests/docs/test_semdogfood_evidence_contract.py", "specs/phase-plans-v7.md"),
    ("plans/phase-plan-v1-p19.md", "docs/status/SEMANTIC_DOGFOOD_REBUILD.md"),
    ("docs/status/SEMANTIC_DOGFOOD_REBUILD.md", "ai_docs/qdrant.md"),
    (
        "final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md",
        "scripts/generate_final_optimized_report.py",
    ),
    ("specs/phase-plans-v7.md", "ai_docs/qdrant.md"),
    ("docs/SUPPORT_MATRIX.md", "ai_docs/qdrant.md"),
    ("scripts/verify_mcp_retrieval.py", "docs/status/semantic_tail_9.md"),
    ("scripts/index_all_repos_semantic_full.py", "docs/status/semantic_tail_10.md"),
    ("scripts/migrate_to_centralized.py", "docs/status/semantic_tail_12.md"),
    ("tests/root_tests/test_mcp_database_efficiency.py", "docs/status/semantic_tail_14.md"),
    (
        ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/heartbeat.json",
        "docs/status/semantic_tail_15.md",
    ),
    (
        ".codex/phase-loop/runs/20260425T051448Z-01-garecut-execute/heartbeat.json",
        "docs/status/semantic_tail_16.md",
    ),
    (
        ".codex/phase-loop/runs/20260427T081704Z-09-ciflow-execute/launch.json",
        ".codex/phase-loop/runs/20260424T225641Z-01-garel-execute/heartbeat.json",
    ),
    ("tests/test_dispatcher_extension_gating.py", "tests/docs/test_semincr_contract.py"),
    ("docs/runbooks/operator-guide.md", "docs/status/SEMANTIC_DOGFOOD_REBUILD.md"),
    ("docs/status/semantic_tail_4.md", "docs/status/SEMANTIC_DOGFOOD_REBUILD.md"),
    ("ai_docs/celery_overview.md", "ai_docs/qdrant.md"),
    ("docs/status/semantic_tail.md", "docs/status/SEMANTIC_DOGFOOD_REBUILD.md"),
    ("docs/status/semantic_tail_2.md", "docs/status/SEMANTIC_DOGFOOD_REBUILD.md"),
    ("docs/status/SEMANTIC_DOGFOOD_REBUILD.md", "docs/status/semantic_tail.md"),
    ("docs/status/semantic_tail_3.md", "docs/status/SEMANTIC_DOGFOOD_REBUILD.md"),
]


def _trace_path_manager(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"
    repo_info.index_path.touch()
    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}
    manager = _make_manager(registry)
    manager._resolve_ctx = MagicMock(
        return_value=_make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    )
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)
    return manager, repo_info, Path(repo_info.index_location) / "force_full_exit_trace.json"


def _lexical_snapshot(last, in_flight):
    return {
        "stage": "lexical_walking",
        "stage_family": "lexical",
        "blocker_source": "lexical_mutation",
        "lexical_stage": "walking",
        "semantic_stage": "not_run",
        "last_progress_path": str(last),
        "in_flight_path": str(in_flight),
    }


def _trace_fields(trace):
    keys = ("status", "stage", "stage_family", "blocker_source")
    return tuple(trace[key] for key in (*keys, "last_progress_path", "in_flight_path"))


def test_force_full_progress_and_status_keep_each_reported_path_unchanged(tmp_path):
    manager, repo_info, trace_path = _trace_path_manager(tmp_path)
    callback = manager._make_force_full_progress_callback(
        repo_info=repo_info,
        current_commit=repo_info.current_commit,
        indexed_commit_before=repo_info.last_indexed_commit,
    )
    seen, expected = [], []
    for pair in _REPORTED_PATH_PAIRS:
        last, in_flight = (str(repo_info.path / path) for path in pair)
        callback(_lexical_snapshot(last, in_flight))
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        seen.append(_trace_fields(trace))
        trace_path.write_text(json.dumps({**trace, "status": "interrupted"}), encoding="utf-8")
        status = manager.get_repository_status(repo_info.repository_id)
        seen.append(_trace_fields(status["force_full_exit_trace"]))
        lexical = ("lexical_walking", "lexical", "lexical_mutation", last, in_flight)
        expected += [("running", *lexical), ("interrupted", *lexical)]

    assert seen == expected


def test_force_full_sync_keeps_each_final_path_unchanged(tmp_path, monkeypatch):
    manager, repo_info, trace_path = _trace_path_manager(tmp_path)
    # Two slow cleanup steps that run on every sync and have no part in the trace.
    monkeypatch.setattr("gc.collect", lambda *_args: 0)
    manager._prune_superseded_generations = MagicMock()
    seen, expected = [], []
    for pair in _CRASHED_PATH_PAIRS:
        last, in_flight = (str(repo_info.path / path) for path in pair)

        def _crash(repo_id, _ctx, progress_callback=None):
            progress_callback(_lexical_snapshot(last, in_flight))
            raise RuntimeError("synthetic crash")

        manager._full_index = MagicMock(side_effect=_crash)
        with pytest.raises(RuntimeError, match="synthetic crash"):
            manager.sync_repository_index(repo_info.repository_id, force_full=True)
        seen.append(_trace_fields(json.loads(trace_path.read_text(encoding="utf-8"))))
        expected.append(
            ("interrupted", "lexical_walking", "lexical", "lexical_mutation", last, in_flight)
        )
    for pair in _TIMED_OUT_PATH_PAIRS:
        last, in_flight = (str(repo_info.path / path) for path in pair)
        message = f"Lexical indexing timed out while processing {pair[1]}"
        manager._full_index = MagicMock(
            return_value=UpdateResult(
                indexed=3,
                failed=1,
                errors=[message],
                low_level={
                    "lexical_stage": "blocked_file_timeout",
                    "lexical_files_attempted": 4,
                    "lexical_files_completed": 3,
                    "last_progress_path": last,
                    "in_flight_path": in_flight,
                    "low_level_blocker": {"code": "lexical_file_timeout", "message": message},
                },
                semantic={"semantic_stage": "not_run"},
            )
        )
        result = manager.sync_repository_index(repo_info.repository_id, force_full=True)
        assert result.action == "failed"
        seen.append(_trace_fields(json.loads(trace_path.read_text(encoding="utf-8"))))
        expected.append(
            (
                "completed",
                "force_full_failed",
                "final_closeout",
                "lexical_mutation",
                last,
                in_flight,
            )
        )

    assert seen == expected
    manager.registry.update_indexed_commit.assert_not_called()


def test_force_full_sync_terminalizes_running_trace_when_same_devcontainer_relapse_persists(
    tmp_path,
):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"
    repo_info.index_path.touch()

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}

    manager = _make_manager(registry)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)

    blocked_file = repo / ".devcontainer" / "devcontainer.json"

    def _crashing_full_index(repo_id, _ctx, progress_callback=None):
        assert progress_callback is not None
        progress_callback(
            {
                "stage": "lexical_walking",
                "stage_family": "lexical",
                "blocker_source": "lexical_mutation",
                "lexical_stage": "walking",
                "semantic_stage": "not_run",
                "last_progress_path": str(blocked_file),
                "in_flight_path": None,
                "summary_call_timed_out": False,
                "summary_call_file_path": None,
                "summary_call_chunk_ids": [],
                "summary_call_timeout_seconds": None,
            }
        )
        raise RuntimeError("synthetic crash after renewed devcontainer relapse")

    manager._full_index = MagicMock(side_effect=_crashing_full_index)

    with pytest.raises(RuntimeError, match="synthetic crash after renewed devcontainer relapse"):
        manager.sync_repository_index(repo_info.repository_id, force_full=True)

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["status"] == "interrupted"
    assert trace["stage"] == "lexical_walking"
    assert trace["stage_family"] == "lexical"
    assert trace["current_commit"] == commit
    assert trace["indexed_commit_before"] == "older-indexed-commit"
    assert trace["last_progress_path"] == str(blocked_file)
    assert trace["in_flight_path"] is None
    assert trace["blocker_source"] == "lexical_mutation"
    assert ".devcontainer/post_create.sh" not in (trace.get("last_progress_path") or "")
    assert "tests/test_reindex_resume.py" not in (trace.get("last_progress_path") or "")
    assert "scripts/validate_mcp_comprehensive.py" not in (trace.get("last_progress_path") or "")
    assert "tests/root_tests/run_reranking_tests.py" not in (trace.get("last_progress_path") or "")
    registry.update_indexed_commit.assert_not_called()


def test_get_repository_status_includes_force_full_exit_trace(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace_path.write_text(
        json.dumps(
            {
                "status": "interrupted",
                "stage": "blocked_summary_call_timeout",
                "stage_family": "semantic_closeout",
                "trace_timestamp": "2026-04-29T09:00:00Z",
                "current_commit": commit,
                "indexed_commit_before": "older-indexed-commit",
                "last_progress_path": str(repo / "README.md"),
                "in_flight_path": str(repo / "README.md"),
                "summary_call_timed_out": True,
                "summary_call_file_path": str(repo / "README.md"),
                "summary_call_chunk_ids": ["chunk-1"],
                "summary_call_timeout_seconds": 30.0,
                "blocker_source": "summary_call_shutdown",
            }
        ),
        encoding="utf-8",
    )

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    manager = GitAwareIndexManager(registry=registry, dispatcher=MagicMock())
    status = manager.get_repository_status(repo_info.repository_id)

    assert status["force_full_exit_trace"]["status"] == "interrupted"
    assert status["force_full_exit_trace"]["stage"] == "blocked_summary_call_timeout"
    assert status["force_full_exit_trace"]["stage_family"] == "semantic_closeout"
    assert status["force_full_exit_trace"]["blocker_source"] == "summary_call_shutdown"


def test_get_repository_status_terminalizes_inactive_running_force_full_trace(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace_path.write_text(
        json.dumps(
            {
                "status": "running",
                "stage": "lexical_walking",
                "stage_family": "lexical",
                "trace_timestamp": "2026-04-29T11:00:00Z",
                "current_commit": commit,
                "indexed_commit_before": "older-indexed-commit",
                "last_progress_path": str(repo / "tests" / "test_p8_historical_sweep.py"),
                "in_flight_path": str(repo / "tests" / "test_p26_public_alpha_decision.py"),
                "process_id": 999999,
                "blocker_source": "lexical_mutation",
            }
        ),
        encoding="utf-8",
    )

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    manager = GitAwareIndexManager(registry=registry, dispatcher=MagicMock())
    status = manager.get_repository_status(repo_info.repository_id)

    assert status["force_full_exit_trace"]["status"] == "interrupted"
    assert status["force_full_exit_trace"]["stage"] == "lexical_walking"
    assert status["force_full_exit_trace"]["stage_family"] == "lexical"
    assert status["force_full_exit_trace"]["last_progress_path"] == str(
        repo / "tests" / "test_p8_historical_sweep.py"
    )
    assert status["force_full_exit_trace"]["in_flight_path"] == str(
        repo / "tests" / "test_p26_public_alpha_decision.py"
    )


def test_force_full_sync_does_not_advance_commit_when_low_level_blocker_fires(tmp_path):
    repo = _make_git_repo(tmp_path)
    old_commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, old_commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": old_commit, "branch": "main"}

    manager = GitAwareIndexManager(registry=registry, dispatcher=MagicMock())
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)
    manager._full_index = MagicMock(
        return_value=UpdateResult(
            indexed=0,
            failed=1,
            errors=["Lexical indexing timed out while processing hello.py"],
            low_level={
                "lexical_stage": "blocked_file_timeout",
                "lexical_files_attempted": 1,
                "lexical_files_completed": 0,
                "last_progress_path": None,
                "in_flight_path": str(repo / "hello.py"),
                "low_level_blocker": {
                    "code": "lexical_file_timeout",
                    "message": "Lexical indexing timed out while processing hello.py",
                },
            },
            semantic={"semantic_stage": "not_run"},
        )
    )

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    assert result.action == "failed"
    assert result.error.startswith("Staged rebuild failed (StagedRebuildError: ")


def test_force_full_sync_does_not_advance_commit_when_later_root_test_pair_blocks(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    repo_info.last_indexed_commit = "older-indexed-commit"
    repo_info.index_path.touch()

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}

    manager = _make_manager(registry)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)

    prior_file = repo / "tests" / "root_tests" / "test_voyage_api.py"
    blocked_file = repo / "tests" / "root_tests" / "run_reranking_tests.py"

    def _blocked_full_index(repo_id, _ctx, progress_callback=None):
        assert progress_callback is not None
        progress_callback(
            {
                "stage": "lexical_walking",
                "stage_family": "lexical",
                "blocker_source": "lexical_mutation",
                "lexical_stage": "walking",
                "semantic_stage": "not_run",
                "last_progress_path": str(prior_file),
                "in_flight_path": str(blocked_file),
                "summary_call_timed_out": False,
                "summary_call_file_path": None,
                "summary_call_chunk_ids": [],
                "summary_call_timeout_seconds": None,
            }
        )
        return UpdateResult(
            indexed=1,
            failed=1,
            errors=["synthetic root-test blocker"],
            low_level={
                "lexical_stage": "blocked_file_timeout",
                "lexical_files_attempted": 2,
                "lexical_files_completed": 1,
                "last_progress_path": str(prior_file),
                "in_flight_path": str(blocked_file),
                "low_level_blocker": {
                    "code": "lexical_file_timeout",
                    "message": "synthetic root-test blocker",
                },
            },
            semantic={"semantic_stage": "not_run"},
        )

    manager._full_index = MagicMock(side_effect=_blocked_full_index)

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert result.action == "failed"
    assert trace["status"] == "completed"
    assert trace["stage"] == "force_full_failed"
    assert trace["stage_family"] == "final_closeout"
    assert trace["current_commit"] == commit
    assert trace["indexed_commit_before"] == "older-indexed-commit"
    assert trace["last_progress_path"] == str(prior_file)
    assert trace["in_flight_path"] == str(blocked_file)
    assert trace["blocker_source"] == "lexical_mutation"
    assert ".devcontainer/devcontainer.json" not in (trace.get("last_progress_path") or "")
    assert "scripts/validate_mcp_comprehensive.py" not in (trace.get("last_progress_path") or "")
    assert "tests/test_artifact_publish_race.py" not in (trace.get("last_progress_path") or "")
    assert "tests/test_reindex_resume.py" not in (trace.get("last_progress_path") or "")
    registry.update_indexed_commit.assert_not_called()


def test_force_full_progress_callback_preserves_archive_tail_successor_handoff(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)

    manager = GitAwareIndexManager(registry=MagicMock(), dispatcher=MagicMock())
    callback = manager._make_force_full_progress_callback(
        repo_info=repo_info,
        current_commit=commit,
        indexed_commit_before="oldercommit",
    )

    prior_file = (
        repo / "analysis_archive" / "scripts_archive" / "scripts_test_files" / "verify_mcp_fix.py"
    )
    prior_file.parent.mkdir(parents=True, exist_ok=True)
    archive_json = repo / "analysis_archive" / "semantic_vs_sql_comparison_1750926162.json"

    callback(
        {
            "stage": "lexical_walking",
            "stage_family": "lexical",
            "blocker_source": "lexical_mutation",
            "last_progress_path": str(prior_file),
            "in_flight_path": str(archive_json),
            "semantic_stage": "not_run",
            "lexical_stage": "walking",
        }
    )

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    first_trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert first_trace["last_progress_path"] == str(prior_file)
    assert first_trace["in_flight_path"] == str(archive_json)

    callback(
        {
            "stage": "force_full_closeout_handoff",
            "stage_family": "final_closeout",
            "blocker_source": "final_closeout",
            "last_progress_path": str(archive_json),
            "in_flight_path": None,
            "semantic_stage": "not_run",
            "lexical_stage": "completed",
        }
    )

    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace["last_progress_path"] == str(archive_json)
    assert trace["in_flight_path"] is None
    assert str(prior_file) not in (trace.get("in_flight_path") or "")
    assert ".devcontainer/devcontainer.json" not in (trace.get("last_progress_path") or "")
    assert "docs/benchmarks/production_benchmark.md" not in (trace.get("last_progress_path") or "")


def test_get_repository_status_preserves_optimized_upload_pair_trace(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace_path.write_text(
        json.dumps(
            {
                "status": "interrupted",
                "stage": "lexical_walking",
                "stage_family": "lexical",
                "trace_timestamp": "2026-04-29T23:19:22Z",
                "current_commit": commit,
                "indexed_commit_before": "older-indexed-commit",
                "last_progress_path": str(repo / "scripts" / "execute_optimized_analysis.py"),
                "in_flight_path": str(repo / "scripts" / "index-artifact-upload-v2.py"),
                "blocker_source": "lexical_mutation",
            }
        ),
        encoding="utf-8",
    )

    registry = MagicMock()
    registry.get_repository.return_value = repo_info

    manager = GitAwareIndexManager(registry=registry, dispatcher=MagicMock())
    status = manager.get_repository_status(repo_info.repository_id)

    assert status["force_full_exit_trace"]["status"] == "interrupted"
    assert status["force_full_exit_trace"]["stage"] == "lexical_walking"
    assert status["force_full_exit_trace"]["stage_family"] == "lexical"
    assert status["force_full_exit_trace"]["last_progress_path"] == str(
        repo / "scripts" / "execute_optimized_analysis.py"
    )
    assert status["force_full_exit_trace"]["in_flight_path"] == str(
        repo / "scripts" / "index-artifact-upload-v2.py"
    )
    assert "create_claude_code_aware_report.py" not in (
        status["force_full_exit_trace"]["last_progress_path"] or ""
    )


def test_force_full_sync_durable_trace_moves_past_optimized_upload_pair(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    prior_script = repo / "scripts" / "execute_optimized_analysis.py"
    blocked_script = repo / "scripts" / "index-artifact-upload-v2.py"
    later_file = repo / "docs" / "status" / "semantic_tail_8.md"
    later_file.parent.mkdir(parents=True, exist_ok=True)

    registry = MagicMock()
    registry.get_repository.return_value = repo_info
    registry.update_git_state.return_value = {"commit": commit, "branch": "main"}

    manager = GitAwareIndexManager(registry=registry, dispatcher=MagicMock())
    manager._resolve_ctx = MagicMock(return_value=ctx)
    manager._index_exists = MagicMock(return_value=True)
    manager._index_path_has_durable_rows = MagicMock(return_value=True)
    manager._full_index = MagicMock(
        return_value=UpdateResult(
            indexed=3,
            failed=1,
            errors=["Lexical indexing timed out while processing docs/status/semantic_tail_8.md"],
            low_level={
                "lexical_stage": "blocked_file_timeout",
                "lexical_files_attempted": 4,
                "lexical_files_completed": 3,
                "last_progress_path": str(blocked_script),
                "in_flight_path": str(later_file),
                "low_level_blocker": {
                    "code": "lexical_file_timeout",
                    "message": "Lexical indexing timed out while processing docs/status/semantic_tail_8.md",
                },
            },
            semantic={"semantic_stage": "not_run"},
        )
    )

    result = manager.sync_repository_index(repo_info.repository_id, force_full=True)

    trace_path = Path(repo_info.index_location) / "force_full_exit_trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    assert result.action == "failed"
    assert trace["status"] == "completed"
    assert trace["stage"] == "force_full_failed"
    assert trace["stage_family"] == "final_closeout"
    assert trace["blocker_source"] == "lexical_mutation"
    assert trace["last_progress_path"] == str(blocked_script)
    assert trace["in_flight_path"] == str(later_file)
    assert str(prior_script) not in (trace.get("in_flight_path") or "")
    assert "create_claude_code_aware_report.py" not in (trace.get("last_progress_path") or "")
    registry.update_indexed_commit.assert_not_called()


def test_incremental_update_aggregates_semantic_mutation_stats(tmp_path):
    repo = _make_git_repo(tmp_path)
    commit = _get_head_commit(repo)
    repo_info = _make_repo_info(repo, commit)
    ctx = _make_ctx(repo_info.repository_id, repo, repo_info.index_path)

    class SemanticDispatcher(CtxSignatureDispatcher):
        def index_file(self, ctx, path):
            result = super().index_file(ctx, path)
            result.semantic = {
                "summaries_written": 1,
                "summary_chunks_attempted": 1,
                "semantic_indexed": 1,
                "semantic_stage": "indexed",
            }
            return result

        def move_file(self, ctx, old_path, new_path, content_hash=None):
            result = super().move_file(ctx, old_path, new_path, content_hash)
            result.semantic = {
                "vectors_deleted": 2,
                "summaries_preserved": 1,
                "semantic_stage": "indexed",
            }
            return result

    dispatcher = SemanticDispatcher()
    manager = GitAwareIndexManager(
        registry=MagicMock(get_repository=MagicMock(return_value=repo_info)), dispatcher=dispatcher
    )
    changes = ChangeSet(
        added=[],
        modified=["hello.py"],
        deleted=[],
        renamed=[("old.py", "hello.py")],
    )

    result = manager._incremental_index_update(repo_info.repository_id, ctx, changes)

    assert result.failed == 0
    assert result.semantic is not None
    assert result.semantic["summaries_written"] == 1
    assert result.semantic["semantic_indexed"] == 1
    assert result.semantic["vectors_deleted"] == 2
    assert result.semantic["summaries_preserved"] == 1


# ---------------------------------------------------------------------------
# Per-language degradation when a grammar is unavailable (#117)
# ---------------------------------------------------------------------------

_DEGRADED_FILES = {
    "hello.py": "def hello():\n    return 1\n",
    "other.py": "def other():\n    return 2\n",
    "lib.rs": "pub fn add(a: i32, b: i32) -> i32 {\n    a + b\n}\n",
    "README.md": "# Title\n\nSome text.\n",
    # Enough files that a three-file commit stays incremental.
    **{f"pkg/mod{i}.py": f"def mod{i}():\n    return {i}\n" for i in range(4)},
}


def _git_commit_all(repo: Path, message: str) -> None:
    for args in (["add", "-A"], ["commit", "-q", "-m", message]):
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )


@pytest.fixture
def grammar_availability(monkeypatch):
    """Fake which grammars load offline; never touches the pack or the network."""
    from mcp_server.core import parse_failures
    from mcp_server.plugins.language_registry import get_required_grammars
    from mcp_server.utils import grammar_cache

    state = {"missing": set()}
    # The ``java`` extra is not what these tests are about, and the gate runs without it.
    monkeypatch.setattr(parse_failures, "package_installed", lambda _name: True)
    monkeypatch.setattr(
        grammar_cache,
        "cached_grammars",
        lambda: sorted(set(get_required_grammars()) - state["missing"]),
    )
    monkeypatch.setattr(grammar_cache, "_offline_grammars", None)

    def set_missing(*names):
        state["missing"] = set(names)
        grammar_cache._offline_grammar_set(refresh=True)
        ReadinessClassifier.clear_index_inspection_cache()

    return set_missing


def _degraded_runtime(tmp_path, monkeypatch, files=None):
    from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher

    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_INDEX_STORAGE_PATH", str(tmp_path / "indexes"))
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.chdir(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    for name, content in (files or _DEGRADED_FILES).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content)
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n")
    _git_commit_all(repo, "init")
    registry = RepositoryRegistry(tmp_path / "registry.json")
    repo_id = registry.register_repository(str(repo))
    registry.get(repo_id).index_path.parent.mkdir(parents=True, exist_ok=True)
    dispatcher = EnhancedDispatcher(
        plugins=[],
        enable_advanced_features=False,
        use_plugin_factory=False,
        semantic_search_enabled=False,
        memory_aware=False,
        multi_repo_enabled=False,
    )
    return repo, registry, repo_id, dispatcher, GitAwareIndexManager(registry, dispatcher)


@pytest.fixture
def degraded_runtime(tmp_path, monkeypatch, grammar_availability):
    runtime = _degraded_runtime(tmp_path, monkeypatch)
    try:
        yield runtime
    finally:
        runtime[3].shutdown()
        if runtime[4].store_registry is not None:
            runtime[4].store_registry.shutdown()


def _published_info(registry, repo_id):
    return RepositoryRegistry(registry.registry_path).get(repo_id)


def _published_rows(registry, repo_id) -> dict:
    info = _published_info(registry, repo_id)
    with sqlite3.connect(info.index_path) as conn:
        files = {row[0] for row in conn.execute("SELECT relative_path FROM files")}
        symbols = {
            row[0]
            for row in conn.execute(
                "SELECT f.relative_path FROM symbols s JOIN files f ON f.id = s.file_id"
            )
        }
        chunks = {}
        for path, chunk_id in conn.execute(
            "SELECT f.relative_path, c.chunk_id FROM code_chunks c JOIN files f ON f.id = c.file_id"
        ):
            chunks.setdefault(path, set()).add(chunk_id)
        fts = {
            row[0]
            for row in conn.execute(
                "SELECT f.relative_path FROM fts_code t JOIN files f ON f.id = t.file_id"
            )
        }
        marker = conn.execute(
            "SELECT config_value FROM index_config WHERE config_key = 'grammar_degradation'"
        ).fetchone()
    return {
        "files": files,
        "symbols": symbols,
        "chunks": chunks,
        "fts": fts,
        "marker": json.loads(marker[0]) if marker else None,
    }


_RUST_MARKER = {"version": 1, "languages": {"rust": {"grammars": ["rust"], "deferred_files": 1}}}


def test_degraded_full_rebuild_publishes_other_languages(degraded_runtime, grammar_availability):
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    grammar_availability("rust")

    result = manager.sync_repository_index(repo_id, force_full=True)

    assert result.action == "full_index", result.error
    assert result.degraded_languages == _RUST_MARKER["languages"]
    assert result.readiness["coverage"]["state"] == "degraded"
    rows = _published_rows(registry, repo_id)
    assert {"hello.py", "other.py", "README.md"} <= rows["files"]
    assert "lib.rs" not in rows["files"] | rows["symbols"] | rows["fts"]
    assert "lib.rs" not in rows["chunks"]
    assert rows["marker"] == _RUST_MARKER
    readiness = ReadinessClassifier.classify_registered(_published_info(registry, repo_id))
    assert readiness.ready and readiness.state == RepositoryReadinessState.READY
    assert readiness.coverage["state"] == "degraded"
    assert readiness.coverage["unavailable_languages"] == ["rust"]
    assert readiness.coverage["deferred_files"] == 1


@pytest.mark.parametrize("second_build", ["full", "incremental"])
def test_degraded_rebuild_purges_previous_rows_of_degraded_language(
    degraded_runtime, grammar_availability, second_build
):
    """A grammar that goes missing drops every row of its language, including
    rows the previous generation held, on full and incremental builds alike."""
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    first = manager.sync_repository_index(repo_id, force_full=True)
    assert first.action == "full_index", first.error
    rows = _published_rows(registry, repo_id)
    assert "lib.rs" in rows["files"] and "lib.rs" in rows["chunks"]
    assert "lib.rs" in rows["fts"] and rows["marker"] is None

    grammar_availability("rust")
    if second_build == "full":
        result = manager.sync_repository_index(repo_id, force_full=True)
        assert result.action == "full_index", result.error
    else:
        (repo / "other.py").write_text("def other():\n    return 3\n")
        _git_commit_all(repo, "touch python only")
        result = manager.sync_repository_index(repo_id)
        assert result.action == "incremental_update", result.error

    rows = _published_rows(registry, repo_id)
    assert "lib.rs" not in rows["files"] | rows["symbols"] | rows["fts"]
    assert "lib.rs" not in rows["chunks"]
    assert {"hello.py", "other.py"} <= rows["files"]
    assert rows["marker"] == _RUST_MARKER


def test_incremental_preserves_marker_and_unaffected_chunk_ids(
    degraded_runtime, grammar_availability
):
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    grammar_availability("rust")
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    before = _published_rows(registry, repo_id)

    (repo / "other.py").write_text("def other():\n    return 3\n")
    (repo / "lib.rs").write_text("pub fn sub(a: i32, b: i32) -> i32 {\n    a - b\n}\n")
    (repo / "more.rs").write_text("pub fn one() -> i32 {\n    1\n}\n")
    _git_commit_all(repo, "change python and rust")
    result = manager.sync_repository_index(repo_id)

    assert result.action == "incremental_update", result.error
    after = _published_rows(registry, repo_id)
    assert after["chunks"]["hello.py"] == before["chunks"]["hello.py"]
    assert not {"lib.rs", "more.rs"} & after["files"]
    # Counted from the committed inputs, exactly as a full walk would.
    assert after["marker"] == {
        "version": 1,
        "languages": {"rust": {"grammars": ["rust"], "deferred_files": 2}},
    }


def test_all_files_deferred_refuses_with_grammar_unavailable(
    tmp_path, monkeypatch, grammar_availability
):
    repo, registry, repo_id, dispatcher, manager = _degraded_runtime(
        tmp_path, monkeypatch, files={"lib.rs": _DEGRADED_FILES["lib.rs"]}
    )
    try:
        grammar_availability("rust")
        result = manager.sync_repository_index(repo_id, force_full=True)
        assert result.action == "failed"
        assert result.code == "grammar_unavailable"
        assert "grammars prefetch" in result.error
        info = _published_info(registry, repo_id)
        assert ReadinessClassifier.classify_registered(info).state in {
            RepositoryReadinessState.MISSING_INDEX,
            RepositoryReadinessState.MISSING_PROVENANCE,
        }
    finally:
        dispatcher.shutdown()
        if manager.store_registry is not None:
            manager.store_registry.shutdown()


def test_prefetched_host_has_no_marker(degraded_runtime, grammar_availability):
    """A host with every grammar loadable behaves exactly as before #117."""
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    grammar_availability()
    result = manager.sync_repository_index(repo_id, force_full=True)
    assert result.action == "full_index", result.error
    assert result.degraded_languages is None
    assert result.readiness["coverage"] == {"state": "complete"}
    rows = _published_rows(registry, repo_id)
    assert rows["marker"] is None
    assert {"hello.py", "other.py", "lib.rs"} <= rows["files"]
    readiness = ReadinessClassifier.classify_registered(_published_info(registry, repo_id))
    assert readiness.coverage == {"state": "complete"}


_MORE_RS = "pub fn one() -> i32 {\n    1\n}\n"
_RUST_LOST_MARKER = {
    "version": 1,
    "languages": {"rust": {"grammars": ["rust"], "deferred_files": 2}},
}


def _lose_grammar_after_first_indexed(
    monkeypatch, dispatcher, grammar_availability, suffix, grammar
):
    """Make ``grammar`` unavailable right after the first ``suffix`` file indexes.

    The build's availability snapshot was complete; the loss happens partway
    through the walk (e.g. a language-pack upgrade clearing the cache), so one
    file of the language is already in the stage when the next one fails.
    """
    real_index_file = dispatcher.index_file
    seen = {"indexed": [], "lost": False}

    def index_file(ctx, path, *args, **kwargs):
        mutation = real_index_file(ctx, path, *args, **kwargs)
        if (
            not seen["lost"]
            and Path(path).suffix == suffix
            and mutation.status == IndexResultStatus.INDEXED
        ):
            seen["indexed"].append(Path(path).name)
            seen["lost"] = True
            grammar_availability(grammar)
        return mutation

    monkeypatch.setattr(dispatcher, "index_file", index_file)
    return seen


def _assert_rust_left_out(registry, repo_id, rows):
    """The lost language is deferred and recorded; nothing of it is authoritative."""
    for name in ("lib.rs", "more.rs"):
        assert name not in rows["files"] | rows["symbols"] | rows["fts"], name
        assert name not in rows["chunks"], name
    assert rows["marker"] == _RUST_LOST_MARKER
    readiness = ReadinessClassifier.classify_registered(_published_info(registry, repo_id))
    assert readiness.state == RepositoryReadinessState.READY
    assert readiness.coverage["state"] == "degraded"
    assert readiness.coverage["unavailable_languages"] == ["rust"]
    assert readiness.coverage["deferred_files"] == 2


def test_grammar_lost_mid_full_rebuild_defers_language(
    degraded_runtime, grammar_availability, monkeypatch
):
    """Every grammar loads when the staged full rebuild starts, then rust's
    goes missing partway through: rust is deferred and recorded exactly as if
    it had been missing at the start, the other languages publish, and the
    repair path re-indexes rust once the grammar is back (#117)."""
    repo, registry, repo_id, dispatcher, manager = degraded_runtime
    (repo / "more.rs").write_text(_MORE_RS)
    _git_commit_all(repo, "second rust file")
    grammar_availability()
    seen = _lose_grammar_after_first_indexed(
        monkeypatch, dispatcher, grammar_availability, ".rs", "rust"
    )

    result = manager.sync_repository_index(repo_id, force_full=True)

    assert seen["lost"], "the grammar must be lost partway through the walk"
    assert result.action == "full_index", result.error
    assert result.code is None
    assert result.degraded_languages == _RUST_LOST_MARKER["languages"]
    assert result.readiness["coverage"]["state"] == "degraded"
    rows = _published_rows(registry, repo_id)
    assert {"hello.py", "other.py", "README.md"} <= rows["files"]
    assert rows["chunks"].get("hello.py") and "hello.py" in rows["fts"]
    # The rust file indexed before the loss is purged with the rest of rust.
    _assert_rust_left_out(registry, repo_id, rows)

    grammar_availability()
    assert manager.recoverable_degraded_languages(_published_info(registry, repo_id)) == {"rust"}
    repaired = manager.sync_repository_index(repo_id)
    assert repaired.action == "incremental_update", repaired.error
    rows = _published_rows(registry, repo_id)
    assert {"lib.rs", "more.rs"} <= rows["files"] and rows["marker"] is None


def test_grammar_lost_mid_incremental_build_defers_language(
    degraded_runtime, grammar_availability, monkeypatch
):
    """The same loss during an incremental build: rust (changed and unchanged
    files alike) is left out and recorded, the python change publishes, and
    the unchanged files keep their chunk ids (#117)."""
    repo, registry, repo_id, dispatcher, manager = degraded_runtime
    grammar_availability()
    first = manager.sync_repository_index(repo_id, force_full=True)
    assert first.action == "full_index", first.error
    before = _published_rows(registry, repo_id)
    assert "lib.rs" in before["chunks"] and before["marker"] is None

    (repo / "other.py").write_text("def other():\n    return 3\n")
    (repo / "lib.rs").write_text("pub fn sub(a: i32, b: i32) -> i32 {\n    a - b\n}\n")
    (repo / "more.rs").write_text(_MORE_RS)
    _git_commit_all(repo, "change python and rust")
    seen = _lose_grammar_after_first_indexed(
        monkeypatch, dispatcher, grammar_availability, ".rs", "rust"
    )

    result = manager.sync_repository_index(repo_id)

    assert seen["lost"], "the grammar must be lost partway through the build"
    assert result.action == "incremental_update", result.error
    assert result.code is None
    assert result.degraded_languages == _RUST_LOST_MARKER["languages"]
    rows = _published_rows(registry, repo_id)
    assert {"hello.py", "other.py"} <= rows["files"]
    assert rows["chunks"]["hello.py"] == before["chunks"]["hello.py"]
    with sqlite3.connect(_published_info(registry, repo_id).index_path) as conn:
        content = conn.execute(
            "SELECT t.content FROM fts_code t JOIN files f ON f.id = t.file_id "
            "WHERE f.relative_path = 'other.py'"
        ).fetchall()
    assert any("return 3" in row[0] for row in content)
    _assert_rust_left_out(registry, repo_id, rows)


def _commit_rust_rename(repo: Path) -> None:
    (repo / "other.py").write_text("def other():\n    return 3\n")
    subprocess.run(["git", "mv", "lib.rs", "renamed.rs"], cwd=repo, check=True)
    _git_commit_all(repo, "rename rust, change python")


def _published_moves(registry, repo_id) -> list:
    with sqlite3.connect(_published_info(registry, repo_id).index_path) as conn:
        return conn.execute(
            "SELECT old_relative_path, new_relative_path FROM file_moves ORDER BY id"
        ).fetchall()


def _spy_moves(monkeypatch, dispatcher, before_move=None):
    real_move_file = dispatcher.move_file
    moves = []

    def move_file(ctx, old_path, new_path, *args, **kwargs):
        if before_move is not None:
            before_move()
        mutation = real_move_file(ctx, old_path, new_path, *args, **kwargs)
        moves.append((Path(old_path).name, Path(new_path).name, mutation))
        return mutation

    monkeypatch.setattr(dispatcher, "move_file", move_file)
    return moves


def test_grammar_lost_before_staged_rename_defers_language(
    degraded_runtime, grammar_availability, monkeypatch
):
    """Rust's grammar disappears just before the staged ``move_file`` of a
    committed ``lib.rs -> renamed.rs`` rename: rust is deferred and recorded,
    neither path keeps a row, the python change publishes, and repair indexes
    the renamed file once the grammar is back (#117 review)."""
    repo, registry, repo_id, dispatcher, manager = degraded_runtime
    grammar_availability()
    first = manager.sync_repository_index(repo_id, force_full=True)
    assert first.action == "full_index", first.error
    before = _published_rows(registry, repo_id)
    assert "lib.rs" in before["chunks"]

    _commit_rust_rename(repo)
    moves = _spy_moves(monkeypatch, dispatcher, before_move=lambda: grammar_availability("rust"))
    result = manager.sync_repository_index(repo_id)

    assert [(old, new) for old, new, _ in moves] == [("lib.rs", "renamed.rs")]
    assert result.action == "incremental_update", result.error
    assert result.code is None
    marker = {"version": 1, "languages": {"rust": {"grammars": ["rust"], "deferred_files": 1}}}
    assert result.degraded_languages == marker["languages"]
    rows = _published_rows(registry, repo_id)
    assert rows["marker"] == marker
    for name in ("lib.rs", "renamed.rs"):
        assert name not in rows["files"] | rows["symbols"] | rows["fts"], name
        assert name not in rows["chunks"], name
    # The deferred move is not history of the published generation either.
    assert ("lib.rs", "renamed.rs") not in _published_moves(registry, repo_id)
    assert rows["chunks"]["hello.py"] == before["chunks"]["hello.py"]
    with sqlite3.connect(_published_info(registry, repo_id).index_path) as conn:
        content = conn.execute(
            "SELECT t.content FROM fts_code t JOIN files f ON f.id = t.file_id "
            "WHERE f.relative_path = 'other.py'"
        ).fetchall()
    assert any("return 3" in row[0] for row in content)
    readiness = ReadinessClassifier.classify_registered(_published_info(registry, repo_id))
    assert readiness.state == RepositoryReadinessState.READY
    assert readiness.coverage["unavailable_languages"] == ["rust"]

    grammar_availability()
    repaired = manager.sync_repository_index(repo_id)
    assert repaired.action == "incremental_update", repaired.error
    rows = _published_rows(registry, repo_id)
    assert rows["marker"] is None
    assert "renamed.rs" in rows["files"] and rows["chunks"].get("renamed.rs")
    assert "lib.rs" not in rows["files"]


def test_staged_rename_with_grammars_available_behaves_as_before(
    degraded_runtime, grammar_availability, monkeypatch
):
    """Regression: with every grammar loadable throughout, a committed rename
    is still a staged move that reindexes the new path, exactly as before."""
    repo, registry, repo_id, dispatcher, manager = degraded_runtime
    grammar_availability()
    first = manager.sync_repository_index(repo_id, force_full=True)
    assert first.action == "full_index", first.error
    before = _published_rows(registry, repo_id)

    _commit_rust_rename(repo)
    moves = _spy_moves(monkeypatch, dispatcher)
    result = manager.sync_repository_index(repo_id)

    assert [(old, new) for old, new, _ in moves] == [("lib.rs", "renamed.rs")]
    assert moves[0][2].status == IndexResultStatus.MOVED
    assert result.action == "incremental_update", result.error
    assert result.code is None and result.degraded_languages is None
    assert result.readiness["coverage"] == {"state": "complete"}
    rows = _published_rows(registry, repo_id)
    assert rows["marker"] is None
    assert "lib.rs" not in rows["files"]
    assert "renamed.rs" in rows["files"] and "renamed.rs" in rows["fts"]
    assert rows["chunks"].get("renamed.rs") and "renamed.rs" in rows["symbols"]
    assert _published_moves(registry, repo_id).count(("lib.rs", "renamed.rs")) == 1
    assert rows["chunks"]["hello.py"] == before["chunks"]["hello.py"]


@pytest.mark.parametrize("build", ["full", "incremental"])
def test_prefetched_host_unchanged_mid_build_behaves_as_before(
    degraded_runtime, grammar_availability, monkeypatch, build
):
    """Regression (#117): the staged walk is now always opted in to deferral,
    but on a fully prefetched host where nothing changes mid-build it indexes,
    reports and publishes exactly as before: no file is deferred, the walk's
    stats carry no deferral keys, no marker is written, coverage is complete
    and unchanged files keep their chunk ids."""
    repo, registry, repo_id, dispatcher, manager = degraded_runtime
    grammar_availability()
    stats_seen = []
    scoped_seen = []
    real_index_directory = dispatcher.index_directory
    real_index_file = dispatcher.index_file

    def index_directory(*args, **kwargs):
        stats_seen.append(
            (kwargs.get("grammar_availability"), real_index_directory(*args, **kwargs))
        )
        return stats_seen[-1][1]

    def index_file(ctx, path, *args, **kwargs):
        scoped = getattr(manager, "_scoped_grammar_availability", None)
        scoped_seen.append(scoped(None) if scoped else None)
        return real_index_file(ctx, path, *args, **kwargs)

    monkeypatch.setattr(dispatcher, "index_directory", index_directory)
    monkeypatch.setattr(dispatcher, "index_file", index_file)

    first = manager.sync_repository_index(repo_id, force_full=True)
    assert first.action == "full_index", first.error
    before = _published_rows(registry, repo_id)
    if build == "incremental":
        scoped_seen.clear()
        (repo / "other.py").write_text("def other():\n    return 3\n")
        (repo / "lib.rs").write_text("pub fn sub(a: i32, b: i32) -> i32 {\n    a - b\n}\n")
        _git_commit_all(repo, "change python and rust")
        result = manager.sync_repository_index(repo_id)
        assert result.action == "incremental_update", result.error
        assert result.files_processed == 2
    else:
        result = first

    # Opted in with a complete snapshot ...
    if build == "full":
        assert len(stats_seen) == 1
        availability, stats = stats_seen[0]
        assert availability is not None and availability.complete
        # ... yet the walk's stats have exactly their pre-#117 shape.
        assert "deferred_files" not in stats and "degraded_languages" not in stats
        assert stats["failed_files"] == 0
    else:
        assert scoped_seen and all(a is not None and a.complete for a in scoped_seen)
    # ... and nothing is deferred, marked or left out.
    assert result.code is None and result.degraded_languages is None
    assert result.readiness["coverage"] == {"state": "complete"}
    rows = _published_rows(registry, repo_id)
    assert rows["marker"] is None
    assert set(_DEGRADED_FILES) <= rows["files"]
    for name in ("hello.py", "other.py", "lib.rs"):
        assert rows["chunks"].get(name) and name in rows["fts"], name
    assert rows["chunks"]["hello.py"] == before["chunks"]["hello.py"]
    readiness = ReadinessClassifier.classify_registered(_published_info(registry, repo_id))
    assert readiness.coverage == {"state": "complete"}
    # The scope ends with the build.
    assert getattr(manager, "_scoped_grammar_availability", lambda _: None)(None) is None


def test_create_commit_artifact_refuses_degraded_generation(degraded_runtime, grammar_availability):
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    grammar_availability("rust")
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    manager.registry = RepositoryRegistry(registry.registry_path)
    manager.artifact_manager = MagicMock()
    assert manager.create_commit_artifact(repo_id) is None
    manager.artifact_manager.create_commit_artifact.assert_not_called()


def test_repair_after_grammar_arrival_indexes_only_deferred_files(
    degraded_runtime, grammar_availability, monkeypatch
):
    """Once the grammar loads, the next sync indexes only the left-out language
    through an empty-change-set incremental build: every other file keeps its
    rows and chunk ids byte for byte, and the marker is cleared."""
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    grammar_availability("rust")
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    before = _published_rows(registry, repo_id)
    assert before["marker"] == _RUST_MARKER

    # Still missing: no repair, no rebuild loop.
    assert manager.recoverable_degraded_languages(_published_info(registry, repo_id)) == set()
    assert manager.sync_repository_index(repo_id).action == "up_to_date"

    grammar_availability()
    assert manager.recoverable_degraded_languages(_published_info(registry, repo_id)) == {"rust"}
    monkeypatch.setattr(
        manager,
        "_should_full_reindex",
        MagicMock(side_effect=AssertionError("repair must not consider a full rebuild")),
    )
    result = manager.sync_repository_index(repo_id)

    assert result.action == "incremental_update", result.error
    assert result.files_processed == 1
    assert result.degraded_languages is None
    assert result.readiness["coverage"] == {"state": "complete"}
    after = _published_rows(registry, repo_id)
    assert after["marker"] is None
    assert "lib.rs" in after["files"] and after["chunks"].get("lib.rs")
    assert "lib.rs" in after["fts"]
    for path, chunk_ids in before["chunks"].items():
        assert after["chunks"][path] == chunk_ids, path
    info = _published_info(registry, repo_id)
    assert ReadinessClassifier.classify_registered(info).coverage == {"state": "complete"}
    assert manager.recoverable_degraded_languages(info) == set()
    assert manager.sync_repository_index(repo_id).action == "up_to_date"


def test_a_failed_repair_is_not_repeated_on_every_poll(
    degraded_runtime, grammar_availability, monkeypatch
):
    """It is tried again after a wait, so that one failure does not end all repairs (#233)."""
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    grammar_availability("rust")
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    grammar_availability()
    info = _published_info(registry, repo_id)
    info.staleness_reason = "index_locked"
    assert manager.recoverable_degraded_languages(info) == set()
    info.staleness_reason = "partial_index_failure"
    assert manager.recoverable_degraded_languages(info) == {"rust"}

    tries = []
    monkeypatch.setattr(registry, "get_repository", lambda _repo_id: info)
    monkeypatch.setattr(
        manager,
        "sync_repository_index",
        lambda *_args, **_kwargs: tries.append(1)
        or IndexSyncResult(action="failed", commit="commit"),
    )
    poller = RefPoller(registry, manager, _dispatcher, manager.repo_resolver)
    waits = []
    for expected in (1, 2, 3):
        poller._poll_one(info)
        poller._poll_one(info)
        assert len(tries) == expected
        build, failures, due = poller._failed_builds[repo_id]
        waits.append(due - time.monotonic())
        poller._failed_builds[repo_id] = (build, failures, time.monotonic())
    assert 30 < waits[0] < waits[1] < waits[2]


# ---------------------------------------------------------------------------
# #117 review fixes
# ---------------------------------------------------------------------------


def _artifact_from_live(registry, repo_id, destination: Path) -> Path:
    """Copy the published generation as an extracted artifact directory."""
    destination.mkdir()
    info = _published_info(registry, repo_id)
    with (
        sqlite3.connect(info.index_path) as source,
        sqlite3.connect(destination / "current.db") as target,
    ):
        source.backup(target)
    return destination


def _write_marker(database: Path, languages: dict) -> None:
    with sqlite3.connect(database) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO index_config (config_key, config_value) VALUES (?, ?)",
            ("grammar_degradation", json.dumps({"version": 1, "languages": languages})),
        )


def test_restore_refuses_artifact_with_degradation_marker(
    degraded_runtime, grammar_availability, tmp_path
):
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    before = _published_info(registry, repo_id)
    extracted = _artifact_from_live(registry, repo_id, tmp_path / "artifact")
    _write_marker(extracted / "current.db", {"rust": {"grammars": ["rust"], "deferred_files": 1}})

    with pytest.raises(ValueError, match="degraded grammar coverage"):
        manager.restore_verified_artifact(
            repo_id, extracted, expected_commit=_get_head_commit(repo)
        )
    after = _published_info(registry, repo_id)
    # Refused before any generation mutation: the live index is untouched.
    assert after.index_generation == before.index_generation
    assert not after.staleness_reason


def test_restore_refuses_artifact_missing_admitted_committed_files(
    degraded_runtime, grammar_availability, tmp_path
):
    """An older uploader strips the unknown marker but archives the partial
    rows; restore must not publish them as complete coverage."""
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    extracted = _artifact_from_live(registry, repo_id, tmp_path / "artifact")
    partial = SQLiteStore(str(extracted / "current.db"))
    try:
        repository_id = partial.get_repository(str(repo))["id"]
        assert partial.remove_file("lib.rs", repository_id=repository_id)
    finally:
        partial.close()

    result = manager.restore_verified_artifact(
        repo_id, extracted, expected_commit=_get_head_commit(repo)
    )

    assert result.action == "failed"
    assert result.code == "artifact_incomplete"
    assert "build the index locally" in result.error


def test_complete_restore_publishes_and_clears_a_stale_live_marker(
    degraded_runtime, grammar_availability, tmp_path
):
    repo, registry, repo_id, _dispatcher, manager = degraded_runtime
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    extracted = _artifact_from_live(registry, repo_id, tmp_path / "artifact")
    grammar_availability("rust")
    assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    assert _published_rows(registry, repo_id)["marker"] == _RUST_MARKER
    grammar_availability()

    result = manager.restore_verified_artifact(
        repo_id, extracted, expected_commit=_get_head_commit(repo)
    )

    assert result.action == "full_index", result.error
    rows = _published_rows(registry, repo_id)
    assert rows["marker"] is None
    assert "lib.rs" in rows["files"] and rows["chunks"].get("lib.rs")


def test_all_deferred_refuses_even_with_retained_document_rows(
    tmp_path, monkeypatch, grammar_availability
):
    """Retained history/document rows survive prepare_generation; they must not
    let a generation whose every source file is deferred publish."""
    repo, registry, repo_id, dispatcher, manager = _degraded_runtime(
        tmp_path, monkeypatch, files={"lib.rs": _DEGRADED_FILES["lib.rs"]}
    )
    try:
        assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
        live = _published_info(registry, repo_id).index_path
        with sqlite3.connect(live) as conn:
            repository_id = conn.execute("SELECT id FROM repositories").fetchone()[0]
            file_id = conn.execute(
                "INSERT INTO files (repository_id, path, relative_path, language) "
                "VALUES (?, ?, ?, ?)",
                (repository_id, str(repo / "history/issue-1.md"), "history/issue-1.md", "markdown"),
            ).lastrowid
            conn.execute(
                "INSERT INTO code_chunks (file_id, content, content_start, content_end, "
                "line_start, line_end, chunk_id, node_id, treesitter_file_id, chunk_type) "
                "VALUES (?, 'issue body', 0, 10, 1, 1, 'history:issue-1', 'n1', 't1', 'document')",
                (file_id,),
            )
        ReadinessClassifier.clear_index_inspection_cache()
        grammar_availability("rust")

        result = manager.sync_repository_index(repo_id, force_full=True)

        assert result.action == "failed", result
        assert result.code == "grammar_unavailable"
    finally:
        dispatcher.shutdown()
        if manager.store_registry is not None:
            manager.store_registry.shutdown()


def test_missing_javascript_grammar_defers_typescript_with_sandbox_disabled(
    tmp_path, monkeypatch, grammar_availability
):
    """In-process plugins: admission resolves ``typescript`` from the factory's
    availability state without building the plugin, so ``.ts`` is deferred and
    recorded, and the repair loads the plugin once the grammar arrives."""
    from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
    from mcp_server.plugins.typescript_plugin import plugin as typescript_plugin

    real_language = typescript_plugin._get_ts_language

    def missing_javascript(name):
        if name == "javascript":
            raise RuntimeError("Language 'javascript' not found")
        return real_language(name)

    monkeypatch.setattr(typescript_plugin, "_get_ts_language", missing_javascript)
    files = {
        "hello.py": _DEGRADED_FILES["hello.py"],
        "app.ts": "export function add(a: number, b: number) { return a + b; }\n",
    }
    repo, registry, repo_id, unused, _ = _degraded_runtime(tmp_path, monkeypatch, files=files)
    unused.shutdown()
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")  # in-process plugins
    dispatcher = EnhancedDispatcher(
        enable_advanced_features=False,
        use_plugin_factory=True,
        lazy_load=True,
        semantic_search_enabled=False,
        memory_aware=False,
        multi_repo_enabled=False,
    )
    manager = GitAwareIndexManager(registry, dispatcher)
    try:
        grammar_availability("javascript")
        # Something builds the plugin while the grammar is missing (a watcher
        # event, say); that failed build must not block the later repair.
        assert dispatcher._ensure_plugin_loaded("typescript") is None
        result = manager.sync_repository_index(repo_id, force_full=True)
        assert result.action == "full_index", result.error
        rows = _published_rows(registry, repo_id)
        assert "app.ts" not in rows["files"] and "hello.py" in rows["files"]
        assert rows["marker"]["languages"] == {
            "typescript": {"grammars": ["javascript"], "deferred_files": 1}
        }

        monkeypatch.setattr(typescript_plugin, "_get_ts_language", real_language)
        grammar_availability()
        repaired = manager.sync_repository_index(repo_id)
        assert repaired.action == "incremental_update", repaired.error
        rows = _published_rows(registry, repo_id)
        assert "app.ts" in rows["files"] and rows["marker"] is None
    finally:
        dispatcher.shutdown()
        if manager.store_registry is not None:
            manager.store_registry.shutdown()
