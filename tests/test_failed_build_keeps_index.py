"""A build that fails on one file leaves the previous index in service."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.health.repository_readiness import ReadinessClassifier, RepositoryReadinessState
from mcp_server.plugins.python_plugin.plugin import Plugin as PythonPlugin
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.storage.repository_registry import RepositoryRegistry
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git

READY = RepositoryReadinessState.READY
STALE = RepositoryReadinessState.STALE_COMMIT
MISSING = RepositoryReadinessState.MISSING_PROVENANCE
SEED = {f"stable{number}.py": f"stable_{number} = {number}\n" for number in range(8)}


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A repository behind the real tools, with a parser that raises on ``BOOM``."""
    # In-process plugins, so that the test can break one of them.
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    parse = PythonPlugin.indexFile

    def raising(self, path, content):
        if "BOOM" in content:
            raise ValueError("synthetic parser fault")
        return parse(self, path, content)

    monkeypatch.setattr(PythonPlugin, "indexFile", raising)
    repo, repo_id = build_temp_repo(tmp_path, "badfile", seed_files=SEED)
    with boot_test_server(tmp_path, [repo], seed_indexes=False) as server:
        live = SimpleNamespace(repo=repo, repo_id=repo_id, server=server)
        live.manager = GitAwareIndexManager(
            server.registry, server.dispatcher, server.repo_resolver, server.store_registry
        )
        live.info = lambda: RepositoryRegistry(server.registry.registry_path).get(repo_id)
        live.state = lambda: ReadinessClassifier.classify_registered(live.info()).state

        def commit(name, text):
            (repo / name).write_text(text)
            git(repo, "add", name)
            git(repo, "commit", "-m", name)

        def search(word):
            hits = server.call_tool(
                "search_code", {"repository": str(repo), "query": word, "semantic": False}
            )
            return {Path(hit["file"]).name for hit in hits} if isinstance(hits, list) else hits

        live.commit, live.search = commit, search
        yield live


def _build(live):
    built = live.manager.sync_repository_index(live.repo_id)
    assert (built.action, built.error) == ("full_index", None)
    assert live.search("stable_3") == {"stable3.py"}
    return live.info()


def _assert_names_the_file(live, result):
    assert result.action == "failed"
    for text in (result.error, live.info().last_sync_error):
        assert "bad.py" in text and "synthetic parser fault" in text


def test_first_build_that_fails_publishes_nothing(live):
    live.commit("bad.py", "BOOM = 1\n")
    result = live.manager.sync_repository_index(live.repo_id)
    _assert_names_the_file(live, result)
    assert not result.previous_generation_serving
    assert live.state() not in {READY, STALE}
    assert live.search("stable_3")["code"] == "index_unavailable"

    live.commit("bad.py", "fixed = 1\n")
    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"
    assert live.search("fixed") == {"bad.py"}


def test_failed_update_leaves_the_index_at_its_commit(live):
    before = _build(live)
    live.commit("bad.py", "BOOM = 1\n")
    result = live.manager.sync_repository_index(live.repo_id)
    _assert_names_the_file(live, result)
    assert result.previous_generation_serving and result.failure_recorded
    after = live.info()
    assert after.index_generation == before.index_generation
    assert after.staleness_reason == "partial_index_failure"
    # As before the update was tried: the index is older than HEAD, not unproven.
    assert live.state() == STALE
    assert live.search("stable_3")["readiness"]["state"] == "stale_commit"

    # A second failure, now of a full build, changes nothing.
    _assert_names_the_file(live, live.manager.sync_repository_index(live.repo_id))
    assert live.state() == STALE

    git(live.repo, "reset", "--hard", "HEAD~1")
    assert live.state() == READY
    assert live.search("stable_3") == {"stable3.py"}

    live.commit("bad.py", "fixed = 1\n")
    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"
    assert live.info().staleness_reason is None
    assert live.search("fixed") == {"bad.py"}


def _fail_a_rebuild(live, monkeypatch):
    """Rebuild the indexed commit with a parser that now refuses one of its files."""
    before = _build(live)
    parse = PythonPlugin.indexFile

    def raising(self, path, content):
        if "stable_3" in content:
            raise ValueError("synthetic parser fault")
        return parse(self, path, content)

    with monkeypatch.context() as patch:
        patch.setattr(PythonPlugin, "indexFile", raising)
        result = live.manager.sync_repository_index(live.repo_id, force_full=True)
    assert result.action == "failed" and result.previous_generation_serving
    assert "stable3.py" in result.error and "synthetic parser fault" in result.error
    assert live.info().index_generation == before.index_generation


def test_failed_rebuild_keeps_search_and_shows_the_failure(live, monkeypatch):
    _fail_a_rebuild(live, monkeypatch)
    assert live.search("stable_3") == {"stable3.py"}
    # No build runs, so summaries may still be written into this index.
    resolver = live.server.repo_resolver
    assert resolver.accepts_writes(resolver.resolve_ready(live.repo))
    rows = live.server.call_tool("get_status", {})["repositories"]
    row = next(row for row in rows if row["repo_id"] == live.repo_id)
    assert row["ready"] is True
    assert row["staleness_reason"] == row["rollout_status"] == "partial_index_failure"
    assert "previous index stays in service" in row["rollout_remediation"]

    # The failure is not forgotten: the next sync builds the commit again.
    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"
    assert live.info().staleness_reason is None


def test_failed_reindex_tool_call_still_refuses_the_index(live, monkeypatch):
    """The tool reports ``partial_index_failure`` and that a full rebuild is needed."""

    def broken(*_args, **_kwargs):
        raise RuntimeError("synthetic")

    _fail_a_rebuild(live, monkeypatch)
    assert live.state() == READY
    with monkeypatch.context() as patch:
        patch.setattr(live.manager, "_full_index", broken)
        assert not live.manager.rebuild_repository_index(live.repo_id).previous_generation_serving
    assert live.state() == MISSING


def test_index_replaced_after_a_failed_build_is_refused(live, monkeypatch):
    _fail_a_rebuild(live, monkeypatch)
    database = Path(live.info().index_path)
    copy = database.with_name("copy.db")
    copy.write_bytes(database.read_bytes())
    copy.replace(database)
    assert live.state() == MISSING


@pytest.mark.parametrize("damage", ["missing", "torn", "other generation"])
def test_failed_build_without_a_matching_record_is_refused(live, monkeypatch, damage):
    _fail_a_rebuild(live, monkeypatch)
    record = live.repo / ".mcp-index" / "failed-build.json"
    if damage == "missing":
        record.unlink()
    elif damage == "torn":
        record.write_text(record.read_text()[:-5])
    else:
        record.write_text(
            json.dumps({**json.loads(record.read_text()), "published_generation": "other"})
        )
    assert live.state() == MISSING
    assert live.search("stable_3")["code"] == "index_unavailable"


def test_interrupted_text_build_keeps_the_index(live, monkeypatch):
    _build(live)

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(live.manager, "_full_index", interrupt)
        with pytest.raises(KeyboardInterrupt):
            live.manager.sync_repository_index(live.repo_id, force_full=True)
    assert live.state() == READY
    assert live.search("stable_3") == {"stable3.py"}
