"""Offline checks for explicit lexical-only startup across registered entry points."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from mcp_server.cli import cli, stdio_runner
from mcp_server.cli.bootstrap import initialize_stateless_services
from mcp_server.config import environment, settings
from mcp_server.core.path_resolver import PathResolver
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.indexer.reranker import RerankerFactory
from mcp_server.plugins.plugin_set_registry import PluginSetRegistry
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils import semantic_indexer
from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry
from tests.fixtures.multi_repo import build_temp_repo


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove even conftest's SEMANTIC_SEARCH_ENABLED=false workaround."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "_settings", None)
    monkeypatch.setattr(environment, "_DOTENV_LOADED", False)
    env = {
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "PYTHON_DOTENV_DISABLED": "1",
        "MCP_ENVIRONMENT": "testing",
        "MCP_ALLOWED_ROOTS": str(tmp_path),
        "MCP_REPO_REGISTRY": str(tmp_path / "registry.json"),
        "MCP_INDEX_STORAGE_PATH": str(tmp_path / "indexes"),
        "MCP_MAX_PLUGIN_WORKERS": "1",
        "MCP_DEPLOYMENT_PROFILE": "lexical_only",
    }
    for key in tuple(os.environ):
        if key.startswith(("MCP_", "SEMANTIC_", "RERANK", "GIT_", "QDRANT_")):
            monkeypatch.delenv(key)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def forbid_inference(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("lexical deployment attempted inference initialization or a lease")

    monkeypatch.setattr(SemanticIndexerRegistry, "__init__", forbidden)
    monkeypatch.setattr(SemanticIndexerRegistry, "lease", forbidden)
    monkeypatch.setattr(semantic_indexer.SemanticIndexer, "__init__", forbidden)
    monkeypatch.setattr(semantic_indexer, "create_embedding_provider", forbidden)
    monkeypatch.setattr(EnhancedDispatcher, "_build_reranker", forbidden)
    monkeypatch.setattr(RerankerFactory, "create_default", forbidden)
    monkeypatch.setattr("mcp_server.indexing.summarization.LazyChunkWriter.__init__", forbidden)


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    path, repo_id = build_temp_repo(
        tmp_path, "sample", seed_files={"note.md": "# Test\n\nLarchmarker appears here.\n"}
    )
    assert RepositoryRegistry().register_repository(str(path), artifact_enabled=False) == repo_id
    # Keep the actual Git snapshot, dispatcher walk, SQLite and FTS. Avoid plugin workers.
    plugin = Mock(lang="markdown")
    plugin.indexFile.return_value = {"symbols": []}
    monkeypatch.setattr(PluginSetRegistry, "plugins_for_file", lambda *_: [(plugin, 1.0)])
    return path, repo_id


@pytest.mark.asyncio
async def test_profile_alone_syncs_reindexes_and_searches(
    repository: tuple[Path, str], forbid_inference: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, repo_id = repository
    monkeypatch.chdir(path)
    result = CliRunner().invoke(cli, ["repository", "sync", "--force-full"])
    assert result.exit_code == 0, result.output
    published = RepositoryRegistry().get(repo_id)
    assert published.index_generation
    with closing(sqlite3.connect(published.index_path.as_uri() + "?mode=ro", uri=True)) as db:
        matches = db.execute("SELECT count(*) FROM fts_code WHERE fts_code MATCH 'Larchmarker'")
        assert matches.fetchone() == (1,)

    stores, resolver, dispatcher, registry, manager = initialize_stateless_services()
    try:
        assert dispatcher._semantic_registry is None
        assert not dispatcher._semantic_enabled
        for name, value in {
            "_repo_resolver": resolver,
            "_git_index_manager": manager,
            "dispatcher": dispatcher,
            "_gate": None,
            "_lazy_summarizer": None,
            "sqlite_store": None,
            "initialization_error": None,
        }.items():
            monkeypatch.setattr(stdio_runner, name, value)
        scope = {"repository": path.name}
        rebuild = await stdio_runner.call_tool("reindex", scope)
        assert not rebuild.is_error, rebuild.content
        assert rebuild.structured_content["mode"] == "staged_full"
        assert registry.get(repo_id).index_generation != published.index_generation
        query = {**scope, "query": "Larchmarker"}
        hits = await stdio_runner.call_tool("search_code", query)
        assert not hits.is_error, hits.content
        assert hits.structured_content["results"][0]["file"].endswith("note.md")
        refusal = await stdio_runner.call_tool("search_code", {**query, "semantic": True})
        assert refusal.is_error
        assert refusal.structured_content["code"] == "semantic_not_ready"
    finally:
        dispatcher.shutdown()
        stores.shutdown()


@pytest.mark.asyncio
async def test_local_stdio_skips_semantic_registry_and_lazy_writer(
    tmp_path: Path, forbid_inference: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    discovery = Mock()
    discovery.get_index_info.return_value = {"enabled": True}
    discovery.get_local_index_path.return_value = tmp_path / "local.db"
    plugins = Mock()
    plugins.get_active_plugins.return_value = {}
    plugins._registry.list_plugins.return_value = []
    for name, value in {
        "IndexDiscovery": Mock(return_value=discovery),
        "PluginManager": Mock(return_value=plugins),
        "USE_SIMPLE_DISPATCHER": False,
        "_repo_resolver": Mock(_registry=RepositoryRegistry()),
        "_file_watcher": Mock(),
        "_local_ctx": None,
        "_gate": None,
        "_lazy_summarizer": None,
        "plugin_manager": None,
        "dispatcher": None,
        "sqlite_store": None,
        "initialization_error": None,
    }.items():
        monkeypatch.setattr(stdio_runner, name, value)
    await stdio_runner.initialize_services()
    try:
        assert stdio_runner.initialization_error is None
        assert not stdio_runner.dispatcher._semantic_enabled
        assert stdio_runner.dispatcher._semantic_registry is None
        response = await stdio_runner.call_tool("list_plugins", {})
        assert not response.is_error, response.content
        assert stdio_runner._lazy_summarizer is None
    finally:
        if stdio_runner.dispatcher is not None:
            stdio_runner.dispatcher.shutdown()
        if stdio_runner.sqlite_store is not None:
            stdio_runner.sqlite_store.close()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("SEMANTIC_SEARCH_ENABLED", "true"),
        ("MCP_TEST_SEMANTIC_SEARCH_ENABLED", "true"),
        ("MCP_TEST_SEMANTIC_STRICT_MODE", "1"),
        ("RERANKING_ENABLED", "true"),
        ("RERANKER_TYPE", "flashrank"),
        ("MCP_TEST_RERANKER_TYPE", "endpoint"),
    ],
)
def test_conflicts_fail_before_construction(
    key: str, value: str, forbid_inference: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(key, value)
    for construct in (settings.reload_settings, initialize_stateless_services, EnhancedDispatcher):
        with pytest.raises(ValueError, match=f"lexical_only.*{key.removeprefix('MCP_TEST_')}"):
            construct()


@pytest.mark.parametrize("prefix", ["MCP_TEST_", "MCP_TEST_MCP_"])
def test_prefixed_profile_and_flags_win(
    prefix: str, forbid_inference: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    monkeypatch.setenv(prefix + "DEPLOYMENT_PROFILE", " LEXICAL_ONLY ")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "true")
    monkeypatch.setenv("MCP_TEST_SEMANTIC_SEARCH_ENABLED", "false")
    monkeypatch.setenv("RERANKER_TYPE", "cross-encoder")
    monkeypatch.setenv("MCP_TEST_RERANKER_TYPE", "none")
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "true")
    assert environment.get_env_var(settings.ACTIVE_PROFILE_ENV) == " LEXICAL_ONLY "
    assert not settings.learned_models_allowed()
    assert settings.resolve_active_deployment_profile().is_lexical_only
    loaded = settings.reload_settings()
    assert not loaded.semantic_search_enabled
    assert loaded.reranking.reranker_type == "none"
    stores, _, dispatcher, _, _ = initialize_stateless_services()
    try:
        assert dispatcher._semantic_registry is None
        assert dispatcher._reranker is None
        coordinator = dispatcher._cross_repo_coordinator._inner
        assert not coordinator.enable_semantic and coordinator.reranker is None
    finally:
        dispatcher.shutdown()
        stores.shutdown()


def test_provider_guard_uses_the_effective_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE")
    monkeypatch.setenv("MCP_TEST_DEPLOYMENT_PROFILE", "lexical_only")
    assert settings.deployment_profile_is_explicitly_set()
    assert not settings.commercial_egress_allowed()
    indexer = semantic_indexer.SemanticIndexer.__new__(semantic_indexer.SemanticIndexer)
    with pytest.raises(RuntimeError, match="lexical_only"):
        indexer._enforce_commercial_egress_policy("openai_compatible")


def test_lexical_dispatcher_and_explicit_overrides(forbid_inference: None) -> None:
    dispatcher = EnhancedDispatcher()
    try:
        assert not dispatcher._semantic_enabled
        assert dispatcher._reranker is None
    finally:
        dispatcher.shutdown()
    with pytest.raises(ValueError, match="lexical_only"):
        EnhancedDispatcher(semantic_search_enabled=True)
    with pytest.raises(ValueError, match="lexical_only"):
        EnhancedDispatcher(semantic_indexer_registry=Mock())
    with pytest.raises(ValueError, match="lexical_only"):
        EnhancedDispatcher(reranker_type="cross-encoder")


def test_native_default_is_not_an_explicit_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(environment, "__file__", str(tmp_path / "pkg/config/environment.py"))
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED")
    (tmp_path / ".env.native").write_text("SEMANTIC_SEARCH_ENABLED=true\n")
    assert not settings.reload_settings().semantic_search_enabled
    assert "SEMANTIC_SEARCH_ENABLED" not in os.environ


def test_explicit_cli_conflict_does_not_start_a_build(
    repository: tuple[Path, str],
    forbid_inference: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, repo_id = repository
    monkeypatch.chdir(path)
    monkeypatch.setenv("SEMANTIC_STRICT_MODE", "true")
    # Live logging (``log_cli``) resets sys.stdout and so defeats CliRunner here.
    with pytest.raises(SystemExit) as exited:
        cli.main(["repository", "sync", "--force-full"], prog_name="mcp-index")
    output = capsys.readouterr().err
    assert exited.value.code != 0
    assert "lexical_only" in output and "SEMANTIC_STRICT_MODE" in output
    assert not RepositoryRegistry().get(repo_id).index_generation
    assert not (path / ".mcp-index" / "generations").exists()


@pytest.mark.parametrize(("flag", "enabled"), [(None, True), ("false", False)])
def test_unset_profile_preserves_environment_defaults(
    flag: str | None, enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE")
    if flag is not None:
        monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "true")
        monkeypatch.setenv("MCP_TEST_SEMANTIC_SEARCH_ENABLED", flag)
    assert settings.reload_settings().semantic_search_enabled is enabled
    stores, _, dispatcher, _, _ = initialize_stateless_services()
    try:
        assert dispatcher._semantic_enabled is enabled
        assert (dispatcher._semantic_registry is not None) is enabled
    finally:
        dispatcher.shutdown()
        stores.shutdown()


def test_nonlexical_bootstrap_uses_prefixed_reranker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "standalone_local")
    monkeypatch.setenv("RERANKER_TYPE", "none")
    monkeypatch.setenv("MCP_TEST_RERANKER_TYPE", "flashrank")
    build = Mock(return_value=object())
    monkeypatch.setattr(EnhancedDispatcher, "_build_reranker", build)
    assert settings.reload_settings().reranking.reranker_type == "flashrank"
    stores, _, dispatcher, _, _ = initialize_stateless_services()
    try:
        build.assert_called_once_with("flashrank", endpoint_rerank_transport=None)
        assert dispatcher._reranker is build.return_value
    finally:
        dispatcher.shutdown()
        stores.shutdown()


def test_strict_semantic_failure_publishes_text_but_fails_the_command(
    repository: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, repo_id = repository
    monkeypatch.chdir(path)
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    monkeypatch.setenv("SEMANTIC_STRICT_MODE", "true")
    unavailable = Mock(side_effect=RuntimeError("fixture provider unavailable"))
    monkeypatch.setattr(SemanticIndexerRegistry, "lease", unavailable)
    generations = set()
    # The first command builds the text; the others find only semantic work left.
    for command in (
        ["repository", "sync", "--force-full"],
        ["repository", "sync"],
        ["repository", "sync", "--all"],
        ["artifact", "sync"],
    ):
        unavailable.reset_mock()
        # Live logging (``log_cli``) resets sys.stdout and so defeats CliRunner here.
        with pytest.raises(SystemExit) as exited:
            cli.main(command, prog_name="mcp-index")
        output = capsys.readouterr()
        assert exited.value.code == 1, (command, output)
        # A bulk sync reports the gap but does not retry it at an unchanged commit.
        assert unavailable.called == ("--all" not in command), command
        assert "semantic search is not ready" in output.err, command
        assert "SEMANTIC_STRICT_MODE=true makes that an error" in output.err, command
        generations.add(RepositoryRegistry().get(repo_id).index_generation)

    assert len(generations) == 1 and None not in generations
    published = RepositoryRegistry().get(repo_id)
    assert ReadinessClassifier.classify_registered(published).ready
    store = SQLiteStore(str(published.index_path), path_resolver=PathResolver(path))
    try:
        assert store.search_code_fts("Larchmarker")
        assert not ReadinessClassifier.classify_semantic_registered(published, store).ready
    finally:
        store.close()
