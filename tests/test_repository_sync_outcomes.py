"""Repository sync must check live Git state and return truthful exit status."""

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from click.testing import CliRunner

from mcp_server.cli import repository_commands as commands
from mcp_server.storage.git_index_manager import GitAwareIndexManager, IndexSyncResult
from tests.test_issue_145_rebuild_decisions import _commit_all
from tests.test_v13_data_storage import runtime  # noqa: F401


def test_bulk_sync_discovers_new_head_and_honors_force(runtime):  # noqa: F811
    repo, registry, repo_id, _, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    (repo / "hello.py").write_text("def bulk_sync_sentinel(): pass\n")
    head = _commit_all(repo, "advance while no watcher is running")
    assert not registry.get(repo_id).needs_update()
    result = manager.sync_all_repositories()[repo_id]
    assert result.action in ("incremental_update", "full_index"), result
    info = registry.get(repo_id)
    assert info.last_indexed_commit == head
    assert manager._resolve_ctx(repo_id).sqlite_store.search_code_fts("bulk_sync_sentinel")
    assert manager.sync_all_repositories()[repo_id].action == "up_to_date"
    assert manager.sync_all_repositories(force_full=True)[repo_id].action == "full_index"
    assert registry.get(repo_id).index_generation != info.index_generation


@pytest.fixture
def sync_cli(monkeypatch, tmp_path):
    def registration(name, *, active=True, auto=True):
        return SimpleNamespace(
            name=name,
            path=tmp_path / name,
            registration_id=name + "-owner",
            active=active,
            auto_sync=auto,
        )

    entries = {
        "a": registration("first"),
        "b": registration("second"),
        "c": registration("inactive", active=False),
        "d": registration("manual", auto=False),
    }
    registry = Mock()
    registry.get_repository.side_effect = entries.get
    registry.get_all_repositories.return_value = entries
    registry.get_repositories_needing_update.return_value = []
    manager = object.__new__(GitAwareIndexManager)
    manager.registry = registry
    manager.sync_repository_index = Mock()
    monkeypatch.setattr(commands, "RepositoryRegistry", lambda: registry)
    monkeypatch.setattr(commands, "EnhancedDispatcher", Mock())
    monkeypatch.setattr(commands, "GitAwareIndexManager", Mock(return_value=manager))
    monkeypatch.setattr(
        commands, "reload_settings", lambda: SimpleNamespace(semantic_search_enabled=False)
    )
    return manager.sync_repository_index


@pytest.mark.parametrize("action", ["wrong_branch", "refused", "failed", "unrecognized"])
def test_single_incomplete_sync_is_not_success(sync_cli, action):
    sync_cli.return_value = IndexSyncResult(
        action, commit="", readiness={"remediation": "Switch to main."}
    )
    result = CliRunner().invoke(commands.repository, ["sync", "--repo-id", "a"])
    assert result.exit_code == 1, result.output
    assert action in result.stderr and "Switch to main." in result.stderr


def test_bulk_sync_reports_skips_and_continues_after_refusal(sync_cli):
    sync_cli.side_effect = [
        IndexSyncResult(action="refused", commit="", error="Registration changed"),
        IndexSyncResult(action="full_index", commit="new"),
    ]
    result = CliRunner().invoke(commands.repository, ["sync", "--all", "--force-full"])
    assert result.exit_code == 1, result.output
    assert "first" in result.stderr and "Registration changed" in result.stderr
    assert "second" in result.stdout and "Indexed" in result.stdout
    assert "inactive" in result.stdout and "manual" in result.stdout
    assert sync_cli.call_args_list == [
        call(
            rid,
            expected_registration_id=owner,
            require_auto_sync=True,
            force_full=True,
            reason="operator requested --force-full",
            operator_request=True,
        )
        for rid, owner in (("a", "first-owner"), ("b", "second-owner"))
    ]


@pytest.mark.parametrize("scope", [["--repo-id", "a"], ["--all"]])
def test_unfinished_semantic_work_is_a_warning_with_a_command_that_retries_it(sync_cli, scope):
    sync_cli.return_value = IndexSyncResult(
        action="up_to_date",
        commit="current",
        semantic_incomplete={"stage": "failed", "error": "provider is down"},
    )
    result = CliRunner().invoke(commands.repository, ["sync", *scope])
    assert result.exit_code == 0, result.output
    assert "semantic search is not ready: provider is down" in result.stderr
    # Repeating --all would not retry, and the caller may be in another folder.
    assert "'mcp-index repository sync --repo-id a'" in result.stderr
    # Only a full rebuild gets past a vector folder that will not open again.
    assert "add --force-full" in result.stderr


def test_artifact_sync_warns_about_unfinished_semantic_work(monkeypatch, tmp_path):
    from mcp_server.cli import artifact_commands

    index_path = tmp_path / "current.db"
    index_path.touch()
    info = SimpleNamespace(repository_id="a", path=tmp_path, index_path=index_path)
    manager = Mock()
    manager.sync_repository_index.return_value = IndexSyncResult(
        action="incremental_update",
        commit="new",
        semantic_incomplete={"stage": "failed", "error": "provider is down"},
    )
    monkeypatch.setattr(artifact_commands, "_resolve_repository", lambda _name: info)
    monkeypatch.setattr(artifact_commands, "MultiRepositoryManager", Mock())
    monkeypatch.setattr(artifact_commands, "EnhancedDispatcher", Mock())
    monkeypatch.setattr(
        "mcp_server.storage.git_index_manager.GitAwareIndexManager", Mock(return_value=manager)
    )
    result = CliRunner().invoke(artifact_commands.artifact, ["sync", "--repository", "a"])
    assert result.exit_code == 0, result.output
    assert "semantic search is not ready: provider is down" in result.stderr
    assert "'mcp-index repository sync --repo-id a'" in result.stderr


def test_conflicting_sync_scope_is_refused_before_dispatch(sync_cli):
    result = CliRunner().invoke(commands.repository, ["sync", "--all", "--repo-id", "a"])
    assert result.exit_code == 2
    assert "--all and --repo-id" in result.stderr
    sync_cli.assert_not_called()


def test_bulk_sync_success_with_only_intentional_skips(sync_cli):
    sync_cli.return_value = IndexSyncResult(action="up_to_date", commit="current")
    result = CliRunner().invoke(commands.repository, ["sync", "--all"])
    assert result.exit_code == 0, result.output
    assert result.stdout.count("Already up to date") == 2
    assert result.stdout.count("Skipped") == 2
    assert all(not item.kwargs["force_full"] for item in sync_cli.call_args_list)


def test_detached_repository_without_tracked_branch_cannot_succeed(tmp_path):
    import subprocess

    from mcp_server.storage.repository_registry import RepositoryRegistry
    from tests.test_git_index_manager import _make_git_repo

    repo = _make_git_repo(tmp_path)
    subprocess.run(["git", "branch", "-m", "topic"], cwd=repo, check=True)
    subprocess.run(["git", "switch", "--detach"], cwd=repo, check=True)
    registry = RepositoryRegistry(tmp_path / "registry.json")
    key = registry.register_repository(str(repo))
    assert registry.get(key).tracked_branch is None
    manager = GitAwareIndexManager(registry, dispatcher=None)
    result = manager.sync_all_repositories(force_full=True)[key]
    assert result.action == "refused" and result.error
    assert not registry.get(key).last_indexed_commit
