from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from mcp_server.cli.repository_commands import repository
from mcp_server.storage.multi_repo_manager import RepositoryInfo
from mcp_server.storage.sqlite_store import SQLiteStore


def _repo_info(tmp_path: Path) -> RepositoryInfo:
    repo_path = tmp_path / "repo"
    repo_path.mkdir(exist_ok=True)
    index_base = repo_path / ".mcp-index"
    index_base.mkdir(exist_ok=True)
    index_path = index_base / "current.db"
    (repo_path / ".git").mkdir(exist_ok=True)
    source = repo_path / "README.md"
    source.write_text("repository command fixture\n", encoding="utf-8")
    store = SQLiteStore(str(index_path))
    repository_id = store.ensure_repository_row(repo_path, name="repo")
    store.store_file(
        repository_id,
        path=source,
        relative_path="README.md",
        language="markdown",
    )
    store.close()
    return RepositoryInfo(
        repository_id="repo-1",
        name="repo",
        path=repo_path,
        index_path=index_path,
        language_stats={"python": 1},
        total_files=1,
        total_symbols=1,
        indexed_at=datetime.now(),
        current_commit="abcdef123456",
        last_indexed_commit="abcdef123456",
        current_branch="main",
        tracked_branch="main",
        git_common_dir=str(repo_path / ".git"),
        artifact_enabled=True,
        artifact_backend="local_workspace",
        artifact_health="ready",
        available_semantic_profiles=["commercial_high", "oss_high"],
        index_location=str(index_base),
    )


def _semantic_preflight_ready() -> SimpleNamespace:
    return SimpleNamespace(
        to_dict=lambda: {
            "overall_ready": True,
            "can_write_semantic_vectors": True,
            "effective_config": {
                "selected_profile": "oss_high",
                "collection_name": "code_index__oss_high__v1",
            },
        }
    )


def test_register_sets_local_first_defaults(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    repo_info = _repo_info(tmp_path)

    class FakeRegistry:
        def register_repository(self, path, auto_sync=True, artifact_enabled=True, priority=0):
            return "repo-1"

        def set_artifact_enabled(self, repo_id, enabled):
            return True

        def get_repository(self, repo_id):
            return repo_info

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    result = runner.invoke(repository, ["register", str(repo_path)])

    assert result.exit_code == 0
    assert "Artifact backend: local_workspace" in result.output
    assert "Artifact health: ready" in result.output or "Artifact health: missing" in result.output


def test_list_shows_artifact_readiness_fields(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)
    repo_info.last_recovered_commit = "abcdef123456"

    class FakeRegistry:
        def get_all_repositories(self):
            return {"repo-1": repo_info}

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)

    result = runner.invoke(repository, ["list", "-v"])

    assert result.exit_code == 0
    assert "Artifact backend: local_workspace" in result.output
    assert "Artifact health: ready" in result.output
    assert "Semantic profiles: commercial_high, oss_high" in result.output
    assert "Readiness: ready" in result.output
    assert "Rollout status: ready" in result.output
    assert "Query surface: ready" in result.output


def test_register_surfaces_multiple_worktrees_error(monkeypatch, tmp_path: Path):
    from mcp_server.storage.repository_registry import MultipleWorktreesUnsupportedError

    runner = CliRunner()
    registered = tmp_path / "registered"
    requested = tmp_path / "requested"
    git_common = tmp_path / "common.git"
    requested.mkdir()

    class FakeRegistry:
        def register_repository(self, path, auto_sync=True, artifact_enabled=True, priority=0):
            raise MultipleWorktreesUnsupportedError(
                registered_path=registered,
                requested_path=requested,
                git_common_dir=git_common,
            )

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)

    result = runner.invoke(repository, ["register", str(requested)])

    assert result.exit_code == 1
    assert "multiple_worktrees_unsupported" in result.output
    assert str(registered.resolve()) in result.output
    assert str(requested.resolve()) in result.output
    assert "unregister" in result.output


def test_unregister_removes_repo_from_registry(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)

    class FakeRegistry:
        def get_repository(self, repo_id):
            return repo_info

        def get_all_repositories(self):
            return {"repo-1": repo_info}

        def unregister_repository(self, repo_id):
            return True

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.click.confirm", lambda prompt: True)
    monkeypatch.setattr(
        "mcp_server.plugins.plugin_set_registry.PluginSetRegistry.evict",
        lambda self, repo_id: None,
    )

    result = runner.invoke(repository, ["unregister", "repo-1"])

    assert result.exit_code == 0
    assert "Unregistered repository: repo" in result.output


def test_sync_guidance_matches_local_first_workflow(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)
    dispatcher_options = []

    class FakeRegistry:
        def get_repository_by_path(self, path):
            return repo_info

        def get_repository(self, repo_id):
            return repo_info

        def update_current_commit(self, repo_id):
            return None

    class FakeResult:
        action = "downloaded"
        error = None

    class FakeIndexManager:
        def __init__(self, registry, dispatcher=None, **kwargs):
            pass

        def sync_repository_index(
            self, repo_id, force_full=False, *, expected_registration_id, reason
        ):
            assert expected_registration_id == repo_info.registration_id
            return FakeResult()

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.GitAwareIndexManager", FakeIndexManager)
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.EnhancedDispatcher",
        lambda **kwargs: dispatcher_options.append(kwargs) or object(),
    )
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.reload_settings",
        lambda: SimpleNamespace(semantic_search_enabled=False),
    )
    monkeypatch.setattr("mcp_server.cli.repository_commands.SQLiteStore", lambda path: object())

    result = runner.invoke(repository, ["sync"])

    assert result.exit_code == 0
    assert "Downloaded index from artifact" in result.output
    assert "artifact reconcile-workspace" in result.output
    assert dispatcher_options == [{"semantic_search_enabled": False}]


def test_status_reports_rollout_and_query_surfaces(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)
    repo_info.staleness_reason = "partial_index_failure"

    class FakeRegistry:
        def get_repository_by_path(self, path):
            return repo_info

    class FakeStoreRegistry:
        @classmethod
        def for_registry(cls, registry):
            return object()

    class FakeRepoResolver:
        def __init__(self, registry, store_registry):
            pass

    class FakeIndexManager:
        def __init__(self, registry, repo_resolver=None, store_registry=None):
            pass

        def get_repository_status(self, repo_id):
            return {
                "repo_id": repo_info.repository_id,
                "name": repo_info.name,
                "path": repo_info.path,
                "current_commit": repo_info.current_commit,
                "last_indexed_commit": repo_info.last_indexed_commit,
                "last_indexed": repo_info.last_indexed,
                "needs_update": True,
                "auto_sync": repo_info.auto_sync,
                "artifact_enabled": repo_info.artifact_enabled,
                "artifact_backend": repo_info.artifact_backend,
                "artifact_health": repo_info.artifact_health,
                "index_exists": True,
                "index_size_mb": 0.1,
                "readiness": "stale_commit",
                "ready": False,
                "remediation": "Run reindex to update the repository index to the current commit.",
                "rollout_status": "partial_index_failure",
                "rollout_remediation": "A required incremental mutation failed.",
                "query_status": "index_unavailable",
                "query_remediation": 'Use native search or follow the readiness remediation; query tools stay fail-closed with safe_fallback: "native_search".',
                "staleness_reason": "partial_index_failure",
                "semantic_readiness": "vectors_missing",
                "semantic_ready": False,
                "semantic_remediation": "Run semantic summary/vector generation for the current profile before semantic queries.",
                "features": {
                    "semantic": {
                        "readiness": {
                            "state": "vectors_missing",
                            "ready": False,
                            "code": "vectors_missing",
                            "remediation": "Run semantic summary/vector generation for the current profile before semantic queries.",
                            "evidence": {
                                "profile_id": "oss_high",
                                "collection": "code_index__oss_high__v1",
                                "total_chunks": 12,
                                "summary_count": 11,
                                "missing_summaries": 1,
                                "vector_link_count": 10,
                                "missing_vectors": 2,
                                "matching_collection_links": 9,
                                "collection_mismatches": 1,
                            },
                        },
                        "preflight": {
                            "overall_ready": False,
                            "can_write_semantic_vectors": False,
                            "blocker": {
                                "code": "collection_missing",
                                "message": "Qdrant collection is missing for the active semantic profile",
                                "remediation": ["Create the expected collection"],
                            },
                        },
                    }
                },
            }

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.StoreRegistry", FakeStoreRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.RepoResolver", FakeRepoResolver)
    monkeypatch.setattr("mcp_server.cli.repository_commands.GitAwareIndexManager", FakeIndexManager)
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.reload_settings",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "oss_high",
            semantic_strict_mode=False,
        ),
    )
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.run_semantic_preflight",
        lambda **kwargs: SimpleNamespace(
            to_dict=lambda: {
                "overall_ready": False,
                "can_write_semantic_vectors": False,
                "blocker": {
                    "code": "collection_missing",
                    "message": "Qdrant collection is missing for the active semantic profile",
                    "remediation": ["Create the expected collection"],
                },
                "effective_config": {
                    "selected_profile": "oss_high",
                    "collection_name": "code_index__oss_high__v1",
                },
            }
        ),
    )

    result = runner.invoke(repository, ["status"])

    assert result.exit_code == 0
    assert "Rollout status: partial_index_failure" in result.output
    assert "Query surface: index_unavailable" in result.output
    assert 'safe_fallback: "native_search"' in result.output
    assert "Artifact health: ready" in result.output
    assert "Semantic readiness: vectors_missing" in result.output
    assert (
        "Semantic remediation: Run semantic summary/vector generation for the current profile before semantic queries."
        in result.output
    )
    assert "Semantic Preflight:" in result.output
    assert "Can write semantic vectors: no" in result.output
    assert "collection_missing" in result.output
    assert "Active profile: oss_high" in result.output
    assert "Active collection: code_index__oss_high__v1" in result.output
    assert "Collection bootstrap state: blocked" in result.output
    assert "Semantic Evidence:" in result.output
    assert "Summary-backed chunks: 11" in result.output
    assert "Chunks missing summaries: 1" in result.output
    assert "Vector-linked chunks: 10" in result.output
    assert "Chunks missing vectors: 2" in result.output
    assert "Active collection: code_index__oss_high__v1" in result.output
    assert "Collection-matched links: 9" in result.output
    assert "Collection mismatches: 1" in result.output


def test_status_reports_durable_force_full_exit_trace(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)
    (repo_info.path / ".mcp-index-ignore").write_text("fast_test_results/fast_report_*.md\n")
    (repo_info.path / "ai_docs").mkdir()
    (repo_info.path / "ai_docs" / "pytest_overview.md").write_text("# pytest\n", encoding="utf-8")

    class FakeRegistry:
        def get_repository_by_path(self, path):
            return repo_info

    class FakeStoreRegistry:
        @classmethod
        def for_registry(cls, registry):
            return object()

    class FakeRepoResolver:
        def __init__(self, registry, store_registry):
            pass

    class FakeIndexManager:
        def __init__(self, registry, repo_resolver=None, store_registry=None):
            pass

        def get_repository_status(self, repo_id):
            return {
                "repo_id": repo_info.repository_id,
                "name": repo_info.name,
                "path": repo_info.path,
                "current_commit": repo_info.current_commit,
                "last_indexed_commit": repo_info.last_indexed_commit,
                "last_indexed": repo_info.last_indexed,
                "needs_update": True,
                "auto_sync": repo_info.auto_sync,
                "artifact_enabled": repo_info.artifact_enabled,
                "artifact_backend": repo_info.artifact_backend,
                "artifact_health": repo_info.artifact_health,
                "index_exists": True,
                "index_size_mb": 0.1,
                "readiness": "stale_commit",
                "ready": False,
                "remediation": "Run reindex to update the repository index to the current commit.",
                "rollout_status": "partial_index_failure",
                "rollout_remediation": "A required incremental mutation failed.",
                "query_status": "index_unavailable",
                "query_remediation": 'Use native search or follow the readiness remediation; query tools stay fail-closed with safe_fallback: "native_search".',
                "staleness_reason": "partial_index_failure",
                "semantic_readiness": "summaries_missing",
                "semantic_ready": False,
                "semantic_remediation": "Run semantic summary/vector generation for the current profile before semantic queries.",
                "force_full_exit_trace": {
                    "status": "interrupted",
                    "stage": "blocked_summary_call_timeout",
                    "stage_family": "semantic_closeout",
                    "trace_timestamp": "2026-04-29T09:00:00Z",
                    "current_commit": "abcdef123456",
                    "indexed_commit_before": "oldercommit",
                    "last_progress_path": str(repo_info.path / "README.md"),
                    "in_flight_path": str(repo_info.path / "README.md"),
                    "summary_call_timed_out": True,
                    "summary_call_file_path": str(repo_info.path / "README.md"),
                    "summary_call_chunk_ids": ["chunk-1"],
                    "summary_call_timeout_seconds": 30.0,
                    "blocker_source": "summary_call_shutdown",
                },
                "features": {"semantic": {"readiness": {"evidence": {}}, "preflight": {}}},
            }

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.StoreRegistry", FakeStoreRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.RepoResolver", FakeRepoResolver)
    monkeypatch.setattr("mcp_server.cli.repository_commands.GitAwareIndexManager", FakeIndexManager)
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.reload_settings",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "oss_high",
            semantic_strict_mode=False,
        ),
    )
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.run_semantic_preflight",
        lambda **kwargs: SimpleNamespace(
            to_dict=lambda: {
                "overall_ready": True,
                "can_write_semantic_vectors": True,
                "effective_config": {
                    "selected_profile": "oss_high",
                    "collection_name": "code_index__oss_high__v1",
                },
            }
        ),
    )

    result = runner.invoke(repository, ["status"])

    assert result.exit_code == 0
    assert (
        "Lexical boundary: ignoring generated fast-test reports matching "
        "fast_test_results/fast_report_*.md" in result.output
    )
    assert (
        "Lexical boundary: using bounded Markdown indexing for ai_docs/*_overview.md"
        in result.output
    )
    assert "Force-full exit trace:" in result.output
    assert "Trace status: interrupted" in result.output
    assert "Trace stage: blocked_summary_call_timeout" in result.output
    assert "Trace stage family: semantic_closeout" in result.output
    assert "Trace timestamp: 2026-04-29T09:00:00Z" in result.output
    assert "Trace blocker source: summary_call_shutdown" in result.output
    assert "Timed-out summary file:" in result.output
    assert "Timed-out summary timeout: 30.0" in result.output


def test_status_reports_storage_closeout_restore_context(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)
    (repo_info.path / ".mcp-index-ignore").write_text("fast_test_results/fast_report_*.md\n")

    class FakeRegistry:
        def get_repository_by_path(self, path):
            return repo_info

    class FakeStoreRegistry:
        @classmethod
        def for_registry(cls, registry):
            return object()

    class FakeRepoResolver:
        def __init__(self, registry, store_registry):
            pass

    class FakeIndexManager:
        def __init__(self, registry, repo_resolver=None, store_registry=None):
            pass

        def get_repository_status(self, repo_id):
            return {
                "repo_id": repo_info.repository_id,
                "name": repo_info.name,
                "path": repo_info.path,
                "current_commit": repo_info.current_commit,
                "last_indexed_commit": repo_info.last_indexed_commit,
                "last_indexed": repo_info.last_indexed,
                "needs_update": True,
                "auto_sync": repo_info.auto_sync,
                "artifact_enabled": repo_info.artifact_enabled,
                "artifact_backend": repo_info.artifact_backend,
                "artifact_health": repo_info.artifact_health,
                "index_exists": True,
                "index_size_mb": 0.1,
                "readiness": "stale_commit",
                "ready": False,
                "remediation": "Run reindex to update the repository index to the current commit.",
                "rollout_status": "partial_index_failure",
                "rollout_remediation": "A required semantic closeout mutation failed.",
                "query_status": "index_unavailable",
                "query_remediation": 'Use native search or follow the readiness remediation; query tools stay fail-closed with safe_fallback: "native_search".',
                "staleness_reason": "partial_index_failure",
                "last_sync_error": "disk I/O error [runtime restored via sqlite_restored+qdrant_preserved_empty]",
                "semantic_readiness": "summaries_missing",
                "semantic_ready": False,
                "semantic_remediation": "Run semantic summary/vector generation for the current profile before semantic queries.",
                "force_full_exit_trace": {
                    "status": "completed",
                    "stage": "runtime_restore_completed",
                    "stage_family": "final_closeout",
                    "trace_timestamp": "2026-04-29T12:00:00Z",
                    "current_commit": "abcdef123456",
                    "indexed_commit_before": "oldercommit",
                    "last_progress_path": str(
                        repo_info.path / "mcp_server" / "document_processing" / "__init__.py"
                    ),
                    "in_flight_path": str(
                        repo_info.path / "mcp_server" / "document_processing" / "chunk_optimizer.py"
                    ),
                    "blocker_source": "storage_closeout",
                    "storage_failure_family": "sqlite_operational",
                    "storage_failure_reason": "disk_io_error",
                    "storage_failure_message": "disk I/O error",
                    "storage_diagnostics": {
                        "status": "degraded",
                        "journal_mode": "WAL",
                        "readonly": True,
                    },
                    "runtime_restore_performed": True,
                    "runtime_restore_mode": "sqlite_restored+qdrant_preserved_empty",
                },
                "features": {"semantic": {"readiness": {"evidence": {}}, "preflight": {}}},
            }

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.StoreRegistry", FakeStoreRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.RepoResolver", FakeRepoResolver)
    monkeypatch.setattr("mcp_server.cli.repository_commands.GitAwareIndexManager", FakeIndexManager)
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.reload_settings",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "oss_high",
            semantic_strict_mode=False,
        ),
    )
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.run_semantic_preflight",
        lambda **kwargs: SimpleNamespace(
            to_dict=lambda: {
                "overall_ready": True,
                "can_write_semantic_vectors": True,
                "effective_config": {
                    "selected_profile": "oss_high",
                    "collection_name": "code_index__oss_high__v1",
                },
            }
        ),
    )

    result = runner.invoke(repository, ["status"])

    assert result.exit_code == 0
    assert "Trace stage: runtime_restore_completed" in result.output
    assert "Trace stage family: final_closeout" in result.output
    assert "Trace blocker source: storage_closeout" in result.output
    assert "Trace storage failure family: sqlite_operational" in result.output
    assert "Trace storage failure reason: disk_io_error" in result.output
    assert "Trace storage failure message: disk I/O error" in result.output
    assert (
        "Trace runtime restore: performed via sqlite_restored+qdrant_preserved_empty"
        in result.output
    )
    assert (
        "Trace storage diagnostics: status=degraded journal_mode=WAL readonly=True" in result.output
    )


def test_status_reports_missing_force_full_exit_trace(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)

    class FakeRegistry:
        def get_repository_by_path(self, path):
            return repo_info

    class FakeStoreRegistry:
        @classmethod
        def for_registry(cls, registry):
            return object()

    class FakeRepoResolver:
        def __init__(self, registry, store_registry):
            pass

    class FakeIndexManager:
        def __init__(self, registry, repo_resolver=None, store_registry=None):
            pass

        def get_repository_status(self, repo_id):
            return {
                "repo_id": repo_info.repository_id,
                "name": repo_info.name,
                "path": repo_info.path,
                "current_commit": repo_info.current_commit,
                "last_indexed_commit": repo_info.last_indexed_commit,
                "last_indexed": repo_info.last_indexed,
                "needs_update": True,
                "auto_sync": repo_info.auto_sync,
                "artifact_enabled": repo_info.artifact_enabled,
                "artifact_backend": repo_info.artifact_backend,
                "artifact_health": repo_info.artifact_health,
                "index_exists": True,
                "index_size_mb": 0.1,
                "readiness": "stale_commit",
                "ready": False,
                "remediation": "Run reindex to update the repository index to the current commit.",
                "rollout_status": "stale_commit",
                "rollout_remediation": "Run reindex to update the repository index to the current commit.",
                "query_status": "index_unavailable",
                "query_remediation": 'Use native search or follow the readiness remediation; query tools stay fail-closed with safe_fallback: "native_search".',
                "staleness_reason": "stale_commit",
                "semantic_readiness": "summaries_missing",
                "semantic_ready": False,
                "semantic_remediation": "Run semantic summary/vector generation for the current profile before semantic queries.",
                "force_full_exit_trace": None,
                "features": {"semantic": {"readiness": {"evidence": {}}, "preflight": {}}},
            }

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.StoreRegistry", FakeStoreRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.RepoResolver", FakeRepoResolver)
    monkeypatch.setattr("mcp_server.cli.repository_commands.GitAwareIndexManager", FakeIndexManager)
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.reload_settings",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "oss_high",
            semantic_strict_mode=False,
        ),
    )
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.run_semantic_preflight",
        lambda **kwargs: SimpleNamespace(
            to_dict=lambda: {
                "overall_ready": True,
                "can_write_semantic_vectors": True,
                "effective_config": {
                    "selected_profile": "oss_high",
                    "collection_name": "code_index__oss_high__v1",
                },
            }
        ),
    )

    result = runner.invoke(repository, ["status"])

    assert result.exit_code == 0
    assert "Force-full exit trace: missing" in result.output
    assert "Trace status:" not in result.output


def test_status_marks_stale_running_force_full_exit_trace(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)
    blocked_test = repo_info.path / "tests" / "test_artifact_publish_race.py"
    blocked_test.parent.mkdir(parents=True)
    blocked_test.write_text("def test_publish_race():\n    assert True\n", encoding="utf-8")

    class FakeRegistry:
        def get_repository_by_path(self, path):
            return repo_info

    class FakeStoreRegistry:
        @classmethod
        def for_registry(cls, registry):
            return object()

    class FakeRepoResolver:
        def __init__(self, registry, store_registry):
            pass

    class FakeIndexManager:
        def __init__(self, registry, repo_resolver=None, store_registry=None):
            pass

        def get_repository_status(self, repo_id):
            return {
                "repo_id": repo_info.repository_id,
                "name": repo_info.name,
                "path": repo_info.path,
                "current_commit": repo_info.current_commit,
                "last_indexed_commit": repo_info.last_indexed_commit,
                "last_indexed": repo_info.last_indexed,
                "needs_update": True,
                "auto_sync": repo_info.auto_sync,
                "artifact_enabled": repo_info.artifact_enabled,
                "artifact_backend": repo_info.artifact_backend,
                "artifact_health": repo_info.artifact_health,
                "index_exists": True,
                "index_size_mb": 0.1,
                "readiness": "stale_commit",
                "ready": False,
                "remediation": "Run reindex to update the repository index to the current commit.",
                "rollout_status": "stale_commit",
                "rollout_remediation": "Run reindex to update the repository index to the current commit.",
                "query_status": "index_unavailable",
                "query_remediation": 'Use native search or follow the readiness remediation; query tools stay fail-closed with safe_fallback: "native_search".',
                "staleness_reason": "stale_commit",
                "semantic_readiness": "summaries_missing",
                "semantic_ready": False,
                "semantic_remediation": "Run semantic summary/vector generation for the current profile before semantic queries.",
                "force_full_exit_trace": {
                    "status": "running",
                    "stage": "lexical_walking",
                    "stage_family": "lexical",
                    "trace_timestamp": "2020-01-01T00:00:00Z",
                    "current_commit": "abcdef123456",
                    "indexed_commit_before": "oldercommit",
                    "last_progress_path": str(repo_info.path / "tests" / "test_benchmarks.py"),
                    "in_flight_path": str(blocked_test),
                    "blocker_source": "lexical_mutation",
                },
                "features": {"semantic": {"readiness": {"evidence": {}}, "preflight": {}}},
            }

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.StoreRegistry", FakeStoreRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.RepoResolver", FakeRepoResolver)
    monkeypatch.setattr("mcp_server.cli.repository_commands.GitAwareIndexManager", FakeIndexManager)
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.reload_settings",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "oss_high",
            semantic_strict_mode=False,
        ),
    )
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.run_semantic_preflight",
        lambda **kwargs: SimpleNamespace(
            to_dict=lambda: {
                "overall_ready": True,
                "can_write_semantic_vectors": True,
                "effective_config": {
                    "selected_profile": "oss_high",
                    "collection_name": "code_index__oss_high__v1",
                },
            }
        ),
    )
    monkeypatch.setenv("MCP_INDEX_LEXICAL_TIMEOUT_SECONDS", "5")

    result = runner.invoke(repository, ["status"])

    assert result.exit_code == 0
    assert "Trace freshness: stale-running snapshot" in result.output
    assert f"Last progress path: {repo_info.path / 'tests' / 'test_benchmarks.py'}" in result.output
    assert f"In-flight path: {blocked_test}" in result.output
    assert (
        "Lexical boundary: using exact bounded Python indexing for "
        "tests/test_artifact_publish_race.py" in result.output
    )
    assert "In-flight path:" in result.output


def test_status_does_not_report_stale_running_for_interrupted_later_test_pair(
    monkeypatch, tmp_path: Path
):
    runner = CliRunner()
    repo_info = _repo_info(tmp_path)
    blocked_test = repo_info.path / "tests" / "test_reindex_resume.py"
    blocked_test.parent.mkdir(parents=True)
    blocked_test.write_text("def test_reindex_resume():\n    assert True\n", encoding="utf-8")
    prior_test = repo_info.path / "tests" / "test_deployment_runbook_shape.py"
    prior_test.write_text("def test_runbook_shape():\n    assert True\n", encoding="utf-8")

    class FakeRegistry:
        def get_repository_by_path(self, path):
            return repo_info

    class FakeStoreRegistry:
        @classmethod
        def for_registry(cls, registry):
            return object()

    class FakeRepoResolver:
        def __init__(self, registry, store_registry):
            pass

    class FakeIndexManager:
        def __init__(self, registry, repo_resolver=None, store_registry=None):
            pass

        def get_repository_status(self, repo_id):
            return {
                "repo_id": repo_info.repository_id,
                "name": repo_info.name,
                "path": repo_info.path,
                "current_commit": repo_info.current_commit,
                "last_indexed_commit": repo_info.last_indexed_commit,
                "last_indexed": repo_info.last_indexed,
                "needs_update": True,
                "auto_sync": repo_info.auto_sync,
                "artifact_enabled": repo_info.artifact_enabled,
                "artifact_backend": repo_info.artifact_backend,
                "artifact_health": repo_info.artifact_health,
                "index_exists": True,
                "index_size_mb": 0.1,
                "readiness": "stale_commit",
                "ready": False,
                "remediation": "Run reindex to update the repository index to the current commit.",
                "rollout_status": "partial_index_failure",
                "rollout_remediation": "A required lexical mutation failed.",
                "query_status": "index_unavailable",
                "query_remediation": 'Use native search or follow the readiness remediation; query tools stay fail-closed with safe_fallback: "native_search".',
                "staleness_reason": "partial_index_failure",
                "semantic_readiness": "summaries_missing",
                "semantic_ready": False,
                "semantic_remediation": "Run semantic summary/vector generation for the current profile before semantic queries.",
                "force_full_exit_trace": {
                    "status": "interrupted",
                    "stage": "lexical_walking",
                    "stage_family": "lexical",
                    "trace_timestamp": "2020-01-01T00:00:00Z",
                    "current_commit": "abcdef123456",
                    "indexed_commit_before": "oldercommit",
                    "last_progress_path": str(prior_test),
                    "in_flight_path": str(blocked_test),
                    "blocker_source": "lexical_mutation",
                },
                "features": {"semantic": {"readiness": {"evidence": {}}, "preflight": {}}},
            }

    monkeypatch.setattr("mcp_server.cli.repository_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.StoreRegistry", FakeStoreRegistry)
    monkeypatch.setattr("mcp_server.cli.repository_commands.RepoResolver", FakeRepoResolver)
    monkeypatch.setattr("mcp_server.cli.repository_commands.GitAwareIndexManager", FakeIndexManager)
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.reload_settings",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "oss_high",
            semantic_strict_mode=False,
        ),
    )
    monkeypatch.setattr(
        "mcp_server.cli.repository_commands.run_semantic_preflight",
        lambda **kwargs: SimpleNamespace(
            to_dict=lambda: {
                "overall_ready": True,
                "can_write_semantic_vectors": True,
                "effective_config": {
                    "selected_profile": "oss_high",
                    "collection_name": "code_index__oss_high__v1",
                },
            }
        ),
    )
    monkeypatch.setenv("MCP_INDEX_LEXICAL_TIMEOUT_SECONDS", "5")

    result = runner.invoke(repository, ["status"])

    assert result.exit_code == 0
    assert "Trace status: interrupted" in result.output
    assert "Trace freshness: stale-running snapshot" not in result.output
    assert f"Last progress path: {prior_test}" in result.output
    assert f"In-flight path: {blocked_test}" in result.output


# Status prints one boundary line per bounded file or pair that exists in the checkout, plus
# trace lines for three named handoffs. Each row is (files, trace status, last progress path,
# in-flight path, every boundary line expected in the "Index Status" and trace sections).
_STATUS_BOUNDARY_CASES = [
    pytest.param(
        ["scripts/create_multi_repo_visual_report.py"],
        "running",
        "scripts/create_multi_repo_visual_report.py",
        "scripts/create_multi_repo_visual_report.py",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/create_multi_repo_visual_report.py"
        ],
        id="visual_report_python_boundary",
    ),
    pytest.param(
        ["scripts/quick_mcp_vs_native_validation.py", "scripts/rerun_failed_native_tests.py"],
        "running",
        "scripts/rerun_failed_native_tests.py",
        "scripts/quick_mcp_vs_native_validation.py",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/quick_mcp_vs_native_validation.py"
        ],
        id="quick_validation_python_boundary",
    ),
    pytest.param(
        ["scripts/run_test_batch.py", "scripts/validate_mcp_comprehensive.py"],
        "interrupted",
        "scripts/run_test_batch.py",
        "scripts/validate_mcp_comprehensive.py",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/validate_mcp_comprehensive.py"
        ],
        id="validate_script_python_boundary",
    ),
    pytest.param(
        ["tests/test_artifact_publish_race.py"],
        "running",
        "tests/test_benchmarks.py",
        "tests/test_artifact_publish_race.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/test_artifact_publish_race.py"
        ],
        id="artifact_publish_race_python_boundary",
    ),
    pytest.param(
        ["tests/root_tests/run_reranking_tests.py", "tests/root_tests/test_voyage_api.py"],
        "interrupted",
        "tests/root_tests/test_voyage_api.py",
        "tests/root_tests/run_reranking_tests.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/root_tests/run_reranking_tests.py"
        ],
        id="run_reranking_tests_python_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_13.md",
            "tests/root_tests/test_mcp_database_efficiency.py",
            "tests/root_tests/test_swift_plugin.py",
        ],
        "interrupted",
        "tests/root_tests/test_mcp_database_efficiency.py",
        "docs/status/semantic_tail_13.md",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/root_tests/test_swift_plugin.py -> tests/root_tests/test_mcp_database_efficiency.py"
        ],
        id="swift_database_efficiency_python_boundary",
    ),
    pytest.param(
        [
            "tests/security/fixtures/mock_plugin/plugin.py",
            "tests/security/test_p24_sandbox_degradation.py",
            "tests/security/test_route_auth_coverage.py",
        ],
        "interrupted",
        "tests/security/test_route_auth_coverage.py",
        "tests/security/test_p24_sandbox_degradation.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/security/test_route_auth_coverage.py -> tests/security/test_p24_sandbox_degradation.py"
        ],
        id="route_auth_sandbox_python_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail.md",
            "scripts/check_index_languages.py",
            "scripts/migrate_large_index_to_multi_repo.py",
        ],
        "interrupted",
        "scripts/check_index_languages.py",
        "docs/status/semantic_tail.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/migrate_large_index_to_multi_repo.py -> scripts/check_index_languages.py"
        ],
        id="script_language_audit_python_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail.md",
            "scripts/preflight_upgrade.sh",
            "scripts/test_mcp_protocol_direct.py",
        ],
        "interrupted",
        "scripts/test_mcp_protocol_direct.py",
        "docs/status/semantic_tail.md",
        [
            "Lexical boundary: using exact bounded shell/Python indexing for scripts/preflight_upgrade.sh -> scripts/test_mcp_protocol_direct.py"
        ],
        id="preflight_upgrade_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_2.md",
            "scripts/claude_code_behavior_simulator.py",
            "scripts/verify_embeddings.py",
        ],
        "interrupted",
        "scripts/claude_code_behavior_simulator.py",
        "docs/status/semantic_tail_2.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/verify_embeddings.py -> scripts/claude_code_behavior_simulator.py"
        ],
        id="verify_simulator_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_3.md",
            "scripts/consolidate_real_performance_data.py",
            "scripts/create_semantic_embeddings.py",
        ],
        "interrupted",
        "scripts/consolidate_real_performance_data.py",
        "docs/status/semantic_tail_3.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/create_semantic_embeddings.py -> scripts/consolidate_real_performance_data.py"
        ],
        id="embed_consolidation_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_4.md",
            "scripts/check_test_index_schema.py",
            "scripts/ensure_test_repos_indexed.py",
        ],
        "interrupted",
        "scripts/ensure_test_repos_indexed.py",
        "docs/status/semantic_tail_4.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/check_test_index_schema.py -> scripts/ensure_test_repos_indexed.py"
        ],
        id="test_repo_index_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_5.md",
            "scripts/identify_working_indexes.py",
            "scripts/index_missing_repos_semantic.py",
        ],
        "interrupted",
        "scripts/identify_working_indexes.py",
        "docs/status/semantic_tail_5.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/index_missing_repos_semantic.py -> scripts/identify_working_indexes.py"
        ],
        id="missing_repo_semantic_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_6.md",
            "scripts/utilities/prepare_index_for_upload.py",
            "scripts/utilities/verify_tool_usage.py",
        ],
        "interrupted",
        "scripts/utilities/verify_tool_usage.py",
        "docs/status/semantic_tail_6.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/utilities/prepare_index_for_upload.py -> scripts/utilities/verify_tool_usage.py"
        ],
        id="utility_verification_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_7.md",
            "scripts/create_claude_code_aware_report.py",
            "scripts/map_repos_to_qdrant.py",
        ],
        "interrupted",
        "scripts/create_claude_code_aware_report.py",
        "docs/status/semantic_tail_7.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/map_repos_to_qdrant.py -> scripts/create_claude_code_aware_report.py"
        ],
        id="qdrant_report_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_8.md",
            "scripts/execute_optimized_analysis.py",
            "scripts/index-artifact-upload-v2.py",
        ],
        "interrupted",
        "scripts/index-artifact-upload-v2.py",
        "docs/status/semantic_tail_8.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/execute_optimized_analysis.py -> scripts/index-artifact-upload-v2.py"
        ],
        id="optimized_upload_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_9.md",
            "scripts/analyze_claude_code_edits.py",
            "scripts/verify_mcp_retrieval.py",
        ],
        "interrupted",
        "scripts/verify_mcp_retrieval.py",
        "docs/status/semantic_tail_9.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/analyze_claude_code_edits.py -> scripts/verify_mcp_retrieval.py"
        ],
        id="edit_retrieval_script_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_10.md",
            "scripts/index_all_repos_semantic_full.py",
            "scripts/run_comprehensive_query_test.py",
        ],
        "interrupted",
        "scripts/index_all_repos_semantic_full.py",
        "docs/status/semantic_tail_10.md",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/run_comprehensive_query_test.py -> scripts/index_all_repos_semantic_full.py"
        ],
        id="comprehensive_query_full_sync_script_boundary",
    ),
    pytest.param(
        ["mcp_server/visualization/__init__.py", "mcp_server/visualization/quick_charts.py"],
        "interrupted",
        "mcp_server/visualization/__init__.py",
        "mcp_server/visualization/quick_charts.py",
        [
            "Lexical boundary: using exact bounded Python indexing for mcp_server/visualization/quick_charts.py"
        ],
        id="visualization_quick_charts_python_boundary",
    ),
    pytest.param(
        [
            "tests/docs/test_gagov_governance_contract.py",
            "tests/docs/test_mre2e_evidence_contract.py",
        ],
        "interrupted",
        "tests/docs/test_mre2e_evidence_contract.py",
        "tests/docs/test_gagov_governance_contract.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/docs/test_mre2e_evidence_contract.py -> tests/docs/test_gagov_governance_contract.py"
        ],
        id="docs_governance_contract_python_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_4.md",
            "tests/docs/test_gaclose_evidence_closeout.py",
            "tests/docs/test_p8_deployment_security.py",
        ],
        "interrupted",
        "tests/docs/test_p8_deployment_security.py",
        "docs/status/semantic_tail_4.md",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/docs/test_gaclose_evidence_closeout.py -> tests/docs/test_p8_deployment_security.py"
        ],
        id="docs_test_tail_python_boundary",
    ),
    pytest.param(
        [
            "tests/security/fixtures/mock_plugin/__init__.py",
            "tests/security/fixtures/mock_plugin/plugin.py",
            "tests/security/test_plugin_sandbox.py",
        ],
        "interrupted",
        "tests/security/fixtures/mock_plugin/__init__.py",
        "tests/security/test_plugin_sandbox.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/security/fixtures/mock_plugin/plugin.py -> tests/security/fixtures/mock_plugin/__init__.py"
        ],
        id="mock_plugin_fixture_python_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_11.md",
            "tests/integration/__init__.py",
            "tests/integration/obs/test_obs_smoke.py",
        ],
        "interrupted",
        "tests/integration/__init__.py",
        "tests/integration/obs/test_obs_smoke.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/integration/__init__.py -> tests/integration/obs/test_obs_smoke.py"
        ],
        id="integration_obs_smoke_python_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_12.md",
            "scripts/migrate_to_centralized.py",
            "scripts/real_strategic_recommendations.py",
        ],
        "interrupted",
        "scripts/real_strategic_recommendations.py",
        "scripts/migrate_to_centralized.py",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/real_strategic_recommendations.py -> scripts/migrate_to_centralized.py"
        ],
        id="centralization_python_boundary",
    ),
    pytest.param(
        [
            "docs/status/semantic_tail_13.md",
            "scripts/demo_centralized_indexes.py",
            "scripts/reindex_current_repository.py",
        ],
        "interrupted",
        "scripts/reindex_current_repository.py",
        "scripts/demo_centralized_indexes.py",
        [
            "Lexical boundary: using exact bounded Python indexing for scripts/reindex_current_repository.py -> scripts/demo_centralized_indexes.py"
        ],
        id="reindex_demo_python_boundary",
    ),
    pytest.param(
        [
            "ai_docs/qdrant.md",
            "tests/docs/test_gabase_ga_readiness_contract.py",
            "tests/docs/test_semincr_contract.py",
        ],
        "interrupted",
        "tests/docs/test_semincr_contract.py",
        "tests/docs/test_gabase_ga_readiness_contract.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/docs/test_semincr_contract.py -> tests/docs/test_gabase_ga_readiness_contract.py"
        ],
        id="docs_contract_tail_python_boundary",
    ),
    pytest.param(
        [
            "ai_docs/qdrant.md",
            "tests/docs/test_garc_rc_soak_contract.py",
            "tests/docs/test_garel_ga_release_contract.py",
        ],
        "interrupted",
        "tests/docs/test_garc_rc_soak_contract.py",
        "tests/docs/test_garel_ga_release_contract.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/docs/test_garc_rc_soak_contract.py -> tests/docs/test_garel_ga_release_contract.py"
        ],
        id="ga_release_docs_tail_python_boundary",
    ),
    pytest.param(
        [
            "specs/phase-plans-v7.md",
            "tests/docs/test_p23_doc_truth.py",
            "tests/docs/test_semdogfood_evidence_contract.py",
        ],
        "interrupted",
        "tests/docs/test_p23_doc_truth.py",
        "tests/docs/test_semdogfood_evidence_contract.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/docs/test_p23_doc_truth.py -> tests/docs/test_semdogfood_evidence_contract.py"
        ],
        id="docs_truth_tail_python_boundary",
    ),
    pytest.param(
        [
            "tests/docs/test_semincr_contract.py",
            "tests/test_dispatcher_extension_gating.py",
            "tests/test_p24_plugin_availability.py",
        ],
        "interrupted",
        "tests/test_p24_plugin_availability.py",
        "tests/test_dispatcher_extension_gating.py",
        [
            "Lexical boundary: using exact bounded Python indexing for tests/test_p24_plugin_availability.py -> tests/test_dispatcher_extension_gating.py"
        ],
        id="p24_plugin_tail_python_boundary",
    ),
    pytest.param(
        [".devcontainer/devcontainer.json"],
        "running",
        ".devcontainer/post_create.sh",
        ".devcontainer/devcontainer.json",
        [
            "Lexical boundary: using exact bounded JSON indexing for .devcontainer/devcontainer.json",
            "Devcontainer tail pair: exact bounded shell-to-JSON handoff preserved lexical progress into .devcontainer/devcontainer.json",
        ],
        id="devcontainer_json_boundary",
    ),
    pytest.param(
        [
            "analysis_archive/scripts_archive/scripts_test_files/verify_mcp_fix.py",
            "analysis_archive/semantic_vs_sql_comparison_1750926162.json",
        ],
        "interrupted",
        "analysis_archive/semantic_vs_sql_comparison_1750926162.json",
        None,
        [
            "Lexical boundary: using exact bounded JSON indexing for analysis_archive/semantic_vs_sql_comparison_1750926162.json after analysis_archive/scripts_archive/scripts_test_files/verify_mcp_fix.py",
            "Archive-tail successor: exact bounded JSON indexing preserved lexical progress beyond {repo}/analysis_archive/scripts_archive/scripts_test_files/verify_mcp_fix.py",
        ],
        id="archive_tail_bounded_successor_when_in_flight_is_null",
    ),
    pytest.param(
        [
            ".codex/phase-loop/archive/20260424T211515Z/events.jsonl",
            ".codex/phase-loop/archive/20260424T211515Z/state.json",
            ".codex/phase-loop/runs/20260424T180441Z-01-gagov-execute/launch.json",
            ".codex/phase-loop/runs/20260427T071807Z-02-artpub-execute/terminal-summary.json",
        ],
        "interrupted",
        ".codex/phase-loop/runs/20260424T180441Z-01-gagov-execute/launch.json",
        ".codex/phase-loop/runs/20260427T071807Z-02-artpub-execute/terminal-summary.json",
        [
            "Lexical boundary: using exact bounded JSON/JSONL indexing for legacy .codex/phase-loop compatibility runtime artifacts while canonical .phase-loop remains authoritative"
        ],
        id="legacy_codex_phase_loop_compatibility_boundary",
    ),
    pytest.param(
        [
            ".codex/phase-loop/archive/20260424T211515Z/events.jsonl",
            ".codex/phase-loop/archive/20260424T211515Z/state.json",
            ".codex/phase-loop/runs/20260427T081107Z-08-ciflow-plan/launch.json",
            ".codex/phase-loop/runs/20260427T081107Z-08-ciflow-plan/terminal-summary.json",
        ],
        "interrupted",
        ".codex/phase-loop/runs/20260427T081107Z-08-ciflow-plan/terminal-summary.json",
        ".codex/phase-loop/runs/20260427T081107Z-08-ciflow-plan/launch.json",
        [],
        id="legacy_codex_phase_loop_relapse_pair",
    ),
    pytest.param(
        [
            ".codex/phase-loop/archive/20260424T211515Z/events.jsonl",
            ".codex/phase-loop/archive/20260424T211515Z/state.json",
            ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/heartbeat.json",
            ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/launch.json",
        ],
        "interrupted",
        ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/launch.json",
        ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/heartbeat.json",
        [],
        id="legacy_codex_phase_loop_heartbeat_pair",
    ),
    pytest.param(
        [
            ".codex/phase-loop/archive/20260424T211515Z/events.jsonl",
            ".codex/phase-loop/archive/20260424T211515Z/state.json",
            ".codex/phase-loop/runs/20260424T190651Z-01-garc-plan/launch.json",
            ".codex/phase-loop/runs/20260427T075236Z-05-idxsafe-repair/terminal-summary.json",
        ],
        "interrupted",
        ".codex/phase-loop/runs/20260424T190651Z-01-garc-plan/launch.json",
        ".codex/phase-loop/runs/20260427T075236Z-05-idxsafe-repair/terminal-summary.json",
        [],
        id="later_legacy_codex_phase_loop_rebound_pair",
    ),
    pytest.param(
        [
            ".codex/phase-loop/archive/20260424T211515Z/events.jsonl",
            ".codex/phase-loop/archive/20260424T211515Z/state.json",
            ".codex/phase-loop/runs/20260427T081704Z-09-ciflow-execute/launch.json",
            ".codex/phase-loop/runs/20260427T081704Z-09-ciflow-execute/terminal-summary.json",
        ],
        "interrupted",
        ".codex/phase-loop/runs/20260427T081704Z-09-ciflow-execute/terminal-summary.json",
        ".codex/phase-loop/runs/20260427T081704Z-09-ciflow-execute/launch.json",
        [],
        id="legacy_codex_phase_loop_ciflow_execute_relapse_pair",
    ),
    pytest.param(
        [
            ".codex/phase-loop/archive/20260424T211515Z/events.jsonl",
            ".codex/phase-loop/archive/20260424T211515Z/state.json",
            ".codex/phase-loop/runs/20260425T051448Z-01-garecut-execute/heartbeat.json",
            ".codex/phase-loop/runs/20260425T051448Z-01-garecut-execute/launch.json",
        ],
        "interrupted",
        ".codex/phase-loop/runs/20260425T051448Z-01-garecut-execute/launch.json",
        ".codex/phase-loop/runs/20260425T051448Z-01-garecut-execute/heartbeat.json",
        [],
        id="legacy_codex_phase_loop_garecut_heartbeat_pair",
    ),
    pytest.param(
        [".devcontainer/devcontainer.json"],
        "interrupted",
        ".devcontainer/devcontainer.json",
        None,
        ["Lexical boundary: using exact bounded JSON indexing for .devcontainer/devcontainer.json"],
        id="same_devcontainer_relapse_without_older_or_later_boundaries",
    ),
    pytest.param(
        [
            ".devcontainer/devcontainer.json",
            ".mcp-index-ignore",
            "mcp_server/cli/repository_commands.py",
        ],
        "interrupted",
        "mcp_server/cli/repository_commands.py",
        None,
        [
            "Lexical boundary: ignoring generated fast-test reports matching fast_test_results/fast_report_*.md",
            "Lexical boundary: fixture repositories under test_workspace/ are ignored during lexical walking",
            "Lexical boundary: using exact bounded JSON indexing for .devcontainer/devcontainer.json",
        ],
        id="test_workspace_boundary_with_post_devcontainer_later_path",
    ),
    pytest.param(
        ["ai_docs/jedi.md"],
        "running",
        "ai_docs/jedi.md",
        "ai_docs/jedi.md",
        ["Lexical boundary: using exact bounded Markdown indexing for ai_docs/jedi.md"],
        id="jedi_markdown_boundary",
    ),
    pytest.param(
        ["ai_docs/black_isort_overview.md", "ai_docs/sqlite_fts5_overview.md"],
        "interrupted",
        "ai_docs/black_isort_overview.md",
        "ai_docs/sqlite_fts5_overview.md",
        ["Lexical boundary: using bounded Markdown indexing for ai_docs/*_overview.md"],
        id="later_ai_docs_overview_boundary",
    ),
    pytest.param(
        ["ai_docs/README.md", "ai_docs/jedi.md", "ai_docs/prometheus_overview.md"],
        "interrupted",
        "ai_docs/prometheus_overview.md",
        "ai_docs/README.md",
        [
            "Lexical boundary: using bounded Markdown indexing for ai_docs/*_overview.md",
            "Lexical boundary: using exact bounded Markdown indexing for ai_docs/jedi.md",
            "Lexical boundary: using exact bounded Markdown indexing for ai_docs/prometheus_overview.md -> ai_docs/README.md",
        ],
        id="ai_docs_readme_tail_boundary",
    ),
    pytest.param(
        ["docs/validation/ga-closeout-decision.md", "docs/validation/mre2e-evidence.md"],
        "interrupted",
        "docs/validation/ga-closeout-decision.md",
        "docs/validation/mre2e-evidence.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for docs/validation/ga-closeout-decision.md",
            "Lexical boundary: using exact bounded Markdown indexing for docs/validation/mre2e-evidence.md",
        ],
        id="validation_markdown_boundaries",
    ),
    pytest.param(
        [
            "docs/api/API-REFERENCE.md",
            "docs/api/OTHER.md",
            "docs/architecture/P2B-known-limits.md",
            "docs/runbooks/ops.md",
        ],
        "interrupted",
        "docs/api/OTHER.md",
        "docs/runbooks/ops.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for docs/architecture/P2B-known-limits.md -> docs/api/API-REFERENCE.md"
        ],
        id="architecture_api_markdown_boundary",
    ),
    pytest.param(
        [
            "docs/benchmarks/mcp_vs_native_benchmark_fullrepo_fireworks_qwen_voyage_local_iter5_rerun.md",
            "docs/benchmarks/production_benchmark.md",
            "docs/status/semantic_tail.md",
        ],
        "interrupted",
        "docs/benchmarks/production_benchmark.md",
        "docs/status/semantic_tail.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for docs/benchmarks/mcp_vs_native_benchmark_fullrepo_fireworks_qwen_voyage_local_iter5_rerun.md -> docs/benchmarks/production_benchmark.md"
        ],
        id="benchmark_markdown_boundary",
    ),
    pytest.param(
        ["ai_docs/qdrant.md", "docs/SUPPORT_MATRIX.md", "docs/markdown-table-of-contents.md"],
        "interrupted",
        "docs/markdown-table-of-contents.md",
        "docs/SUPPORT_MATRIX.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for docs/markdown-table-of-contents.md -> docs/SUPPORT_MATRIX.md"
        ],
        id="support_docs_markdown_boundary",
    ),
    pytest.param(
        [
            ".claude/commands/execute-lane.md",
            ".claude/commands/plan-phase.md",
            "docs/status/semantic_tail.md",
        ],
        "interrupted",
        ".claude/commands/execute-lane.md",
        ".claude/commands/plan-phase.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for .claude/commands/execute-lane.md -> .claude/commands/plan-phase.md"
        ],
        id="claude_command_markdown_boundary",
    ),
    pytest.param(
        [
            "plans/phase-plan-v6-WATCH.md",
            "plans/phase-plan-v7-SEMCODEXLOOPRELAPSETAIL.md",
            "plans/phase-plan-v7-SEMGARELTAIL.md",
        ],
        "interrupted",
        "plans/phase-plan-v7-SEMGARELTAIL.md",
        "plans/phase-plan-v6-WATCH.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for plans/phase-plan-v7-SEMCODEXLOOPRELAPSETAIL.md -> plans/phase-plan-v7-SEMGARELTAIL.md"
        ],
        id="late_v7_phase_plan_markdown_boundary",
    ),
    pytest.param(
        [
            "docs/status/SEMANTIC_DOGFOOD_REBUILD.md",
            "plans/phase-plan-v7-SEMAPIDOCSTAIL.md",
            "plans/phase-plan-v7-SEMVERIFYSIMTAIL.md",
        ],
        "interrupted",
        "plans/phase-plan-v7-SEMVERIFYSIMTAIL.md",
        "plans/phase-plan-v7-SEMAPIDOCSTAIL.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for plans/phase-plan-v7-SEMVERIFYSIMTAIL.md -> plans/phase-plan-v7-SEMAPIDOCSTAIL.md"
        ],
        id="rebound_phase_plan_markdown_boundary",
    ),
    pytest.param(
        [
            "docs/status/SEMANTIC_DOGFOOD_REBUILD.md",
            "plans/phase-plan-v1-p19.md",
            "plans/phase-plan-v6-WATCH.md",
        ],
        "interrupted",
        "plans/phase-plan-v1-p19.md",
        "docs/status/SEMANTIC_DOGFOOD_REBUILD.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for plans/phase-plan-v6-WATCH.md -> plans/phase-plan-v1-p19.md"
        ],
        id="historical_phase_plan_markdown_boundary",
    ),
    pytest.param(
        [
            "docs/status/SEMANTIC_DOGFOOD_REBUILD.md",
            "plans/phase-plan-v1-p13.md",
            "plans/phase-plan-v1-p3.md",
        ],
        "interrupted",
        "plans/phase-plan-v1-p13.md",
        "plans/phase-plan-v1-p3.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for plans/phase-plan-v1-p13.md -> plans/phase-plan-v1-p3.md"
        ],
        id="historical_v1_phase_plan_markdown_boundary",
    ),
    pytest.param(
        [
            "final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md",
            "final_optimized_report_final_report_1750958096/final_report_data.json",
            "scripts/generate_final_optimized_report.py",
        ],
        "interrupted",
        "final_optimized_report_final_report_1750958096/final_report_data.json",
        "final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md",
        [
            "Lexical boundary: using exact bounded JSON indexing for final_optimized_report_final_report_1750958096/final_report_data.json -> final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md",
            "Optimized-report boundary: exact bounded JSON indexing preserved lexical progress into final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md",
        ],
        id="optimized_final_report_boundary",
    ),
    pytest.param(
        [
            "ai_docs/celery_overview.md",
            "ai_docs/qdrant.md",
            "plans/phase-plan-v5-gagov.md",
            "plans/phase-plan-v7-SEMPHASETAIL.md",
        ],
        "interrupted",
        "ai_docs/celery_overview.md",
        "ai_docs/qdrant.md",
        [
            "Lexical boundary: using bounded Markdown indexing for ai_docs/*_overview.md",
            "Lexical boundary: using exact bounded Markdown indexing for plans/phase-plan-v7-SEMPHASETAIL.md -> plans/phase-plan-v5-gagov.md",
        ],
        id="mixed_version_phase_plan_markdown_boundary",
    ),
    pytest.param(
        [
            "ai_docs/qdrant.md",
            "plans/phase-plan-v1-p4.md",
            "plans/phase-plan-v7-SEMJEDI.md",
            "specs/phase-plans-v7.md",
        ],
        "interrupted",
        "specs/phase-plans-v7.md",
        "ai_docs/qdrant.md",
        [
            "Lexical boundary: using exact bounded Markdown indexing for plans/phase-plan-v7-SEMJEDI.md -> plans/phase-plan-v1-p4.md"
        ],
        id="semjedi_p4_phase_plan_markdown_boundary",
    ),
]


@pytest.mark.parametrize(
    "files, trace_status, last_progress, in_flight, expected", _STATUS_BOUNDARY_CASES
)
def test_status_reports_exactly_the_boundaries_present(
    monkeypatch, tmp_path: Path, files, trace_status, last_progress, in_flight, expected
):
    repo_info = _repo_info(tmp_path)
    repo = repo_info.path
    current_commit = "748d4b870b7a68408260745d0777f108a197dc37"
    indexed_commit_before = "e2e9519858c3683c06b152c94a99e52098beaec6"
    semantic_remediation = "Run semantic summary/vector generation for the current profile."
    query_remediation = 'Query tools stay fail-closed with safe_fallback: "native_search".'
    for relative in files:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            (
                "fast_test_results/fast_report_*.md\ntest_workspace/\n"
                if relative == ".mcp-index-ignore"
                else "content\n"
            ),
            encoding="utf-8",
        )

    class FakeIndexManager:
        def __init__(self, registry, repo_resolver=None, store_registry=None):
            pass

        def get_repository_status(self, repo_id):
            return {
                "repo_id": repo_info.repository_id,
                "name": repo_info.name,
                "path": repo,
                "current_commit": repo_info.current_commit,
                "last_indexed_commit": repo_info.last_indexed_commit,
                "last_indexed": repo_info.last_indexed,
                "needs_update": True,
                "auto_sync": repo_info.auto_sync,
                "artifact_enabled": repo_info.artifact_enabled,
                "artifact_backend": repo_info.artifact_backend,
                "artifact_health": repo_info.artifact_health,
                "index_exists": True,
                "index_size_mb": 0.1,
                "readiness": "stale_commit",
                "remediation": "Run reindex to update the repository index to the current commit.",
                "rollout_status": "partial_index_failure",
                "rollout_remediation": "A required lexical mutation failed.",
                "query_status": "index_unavailable",
                "query_remediation": query_remediation,
                "staleness_reason": "partial_index_failure",
                "ready": False,
                "semantic_readiness": "summaries_missing",
                "semantic_ready": False,
                "semantic_remediation": semantic_remediation,
                "force_full_exit_trace": {
                    "status": trace_status,
                    "stage": "lexical_walking",
                    "stage_family": "lexical",
                    "trace_timestamp": "2026-04-29T18:52:55Z",
                    "current_commit": current_commit,
                    "indexed_commit_before": indexed_commit_before,
                    "last_progress_path": last_progress and str(repo / last_progress),
                    "in_flight_path": in_flight and str(repo / in_flight),
                    "blocker_source": "lexical_mutation",
                },
                "features": {"semantic": {"readiness": {"evidence": {}}, "preflight": {}}},
            }

    commands = "mcp_server.cli.repository_commands."
    monkeypatch.setattr(
        commands + "RepositoryRegistry",
        lambda: SimpleNamespace(get_repository_by_path=lambda path: repo_info),
    )
    monkeypatch.setattr(
        commands + "StoreRegistry", SimpleNamespace(for_registry=lambda registry: object())
    )
    monkeypatch.setattr(commands + "RepoResolver", lambda registry, store_registry: object())
    monkeypatch.setattr(commands + "GitAwareIndexManager", FakeIndexManager)
    monkeypatch.setattr(
        commands + "reload_settings",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "oss_high", semantic_strict_mode=False
        ),
    )
    monkeypatch.setattr(
        commands + "run_semantic_preflight", lambda **kwargs: _semantic_preflight_ready()
    )

    result = CliRunner().invoke(repository, ["status"])

    assert result.exit_code == 0, result.output
    expected = [line.format(repo=repo) for line in expected]
    lexical = [line for line in expected if line.startswith("Lexical boundary: ")]
    handoffs = [line for line in expected if line not in lexical]
    # The complete output, so a line or path that does not belong is caught wherever it is printed.
    assert result.output.splitlines() == [
        "Repository: repo",
        f"Path: {repo}",
        "ID: repo-1",
        "",
        "Git Status:",
        "  Current commit: abcdef12",
        "  Indexed commit: abcdef12",
        "  Readiness: stale_commit",
        "  Remediation: Run reindex to update the repository index to the current commit.",
        "  Semantic readiness: summaries_missing",
        f"  Semantic remediation: {semantic_remediation}",
        "  Rollout status: partial_index_failure",
        "  Rollout remediation: A required lexical mutation failed.",
        "  Query surface: index_unavailable",
        f"  Query remediation: {query_remediation}",
        "",
        "Index Status:",
        "  Index size: 0.1 MB",
        "  Last indexed: Unknown",
        "  Staleness reason: partial_index_failure",
        *(f"  {line}" for line in lexical),
        "",
        "Force-full exit trace:",
        f"  Trace status: {trace_status}",
        "  Trace stage: lexical_walking",
        "  Trace stage family: lexical",
        "  Trace timestamp: 2026-04-29T18:52:55Z",
        *(["  Trace freshness: stale-running snapshot"] if trace_status == "running" else []),
        "  Trace blocker source: lexical_mutation",
        f"  Trace current commit: {current_commit}",
        f"  Trace indexed commit before: {indexed_commit_before}",
        *([f"  Last progress path: {repo / last_progress}"] if last_progress else []),
        *([f"  In-flight path: {repo / in_flight}"] if in_flight else []),
        *(f"  {line}" for line in handoffs),
        "",
        "Semantic Preflight:",
        "  Active-profile preflight: ready",
        "  Can write semantic vectors: yes",
        "  Active profile: oss_high",
        "  Active collection: code_index__oss_high__v1",
        "  Collection bootstrap state: reused",
        "",
        "Settings:",
        "  Auto-sync: Yes",
        "  Artifacts: Yes",
        "  Artifact backend: local_workspace",
        "  Artifact health: ready",
    ]


def test_force_full_trace_staleness_covers_snapshot_heartbeat_spacing(monkeypatch):
    """#112: a healthy slow snapshot is not reported as a stale running trace."""
    from datetime import timedelta, timezone

    from mcp_server.cli.repository_commands import _force_full_trace_is_stale

    def trace(stage, age_seconds):
        observed = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
        return {
            "status": "running",
            "stage": stage,
            "trace_timestamp": observed.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        }

    monkeypatch.setenv("MCP_INDEX_LEXICAL_TIMEOUT_SECONDS", "20")
    monkeypatch.delenv("MCP_INDEX_SNAPSHOT_STALL_SECONDS", raising=False)
    monkeypatch.delenv("MCP_INDEX_GIT_TIMEOUT_SECONDS", raising=False)

    # Previously stale after 2 x lexical timeout (40 s).
    assert _force_full_trace_is_stale(trace("snapshot_generation", 60)) is False
    assert _force_full_trace_is_stale(trace("snapshot_generation", 200)) is True
    # Before the first blob heartbeat, one git command may run for the git timeout.
    assert _force_full_trace_is_stale(trace("snapshot_inputs", 200)) is False
    assert _force_full_trace_is_stale(trace("force_full_started", 200)) is False
    assert _force_full_trace_is_stale(trace("snapshot_inputs", 400)) is True
    # Non-snapshot stages keep the lexical threshold, whatever the stall window.
    monkeypatch.setenv("MCP_INDEX_SNAPSHOT_STALL_SECONDS", "300")
    assert _force_full_trace_is_stale(trace("lexical_walking", 60)) is True
    assert _force_full_trace_is_stale(trace("lexical_walking", 30)) is False
    assert _force_full_trace_is_stale(trace("snapshot_generation", 200)) is False
