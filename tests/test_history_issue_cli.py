import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from mcp_server.cli import cli
from mcp_server.config import settings as settings_module
from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.test_git_index_manager import _make_git_repo
from tests.test_v13_data_storage import _build_semantic_fixture, runtime  # noqa: F401


def test_history_ingest_wires_filters_and_prints_metadata_only_summary(monkeypatch, tmp_path):
    captured = {}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "mcp_server.cli.history_commands.get_command_availability",
        lambda _command: SimpleNamespace(available=True, resolved_path="/usr/bin/gh"),
    )

    def _fake_fetch(options):
        captured["options"] = options
        return []

    monkeypatch.setattr("mcp_server.cli.history_commands.fetch_github_issues", _fake_fetch)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "history",
            "ingest",
            "--repo",
            "owner/repo",
            "--label",
            "phase-complete",
            "--label",
            "reflection",
            "--since",
            "2026-07-01",
            "--until",
            "2026-07-06",
            "--state",
            "closed",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["repo"] == "owner/repo"
    assert payload["filters"]["labels"] == ["phase-complete", "reflection"]
    assert payload["filters"]["since"] == "2026-07-01"
    assert payload["filters"]["until"] == "2026-07-06"
    assert payload["filters"]["state"] == "closed"
    assert payload["redaction_posture"] == "metadata_only"
    assert "token" not in result.output.lower()
    assert captured["options"].repo == "owner/repo"


def test_history_ingest_reports_gh_availability_without_secrets(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "mcp_server.cli.history_commands.get_command_availability",
        lambda _command: SimpleNamespace(available=True, resolved_path="/usr/bin/gh"),
    )
    monkeypatch.setattr("mcp_server.cli.history_commands.fetch_github_issues", lambda _options: [])
    runner = CliRunner()
    result = runner.invoke(cli, ["history", "ingest", "--repo", "owner/repo"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["gh"]["available"] is True
    assert payload["gh"]["resolved_path"] == "/usr/bin/gh"


def _issue(number: int, title: str) -> dict:
    return {
        "number": number,
        "title": title,
        "state": "open",
        "labels": [{"name": "reflection"}],
        "createdAt": "2026-07-01T00:00:00Z",
        "updatedAt": "2026-07-02T00:00:00Z",
        "url": f"https://github.com/owner/repo/issues/{number}",
        "body": "privatebody\nLearning: optinonly",
    }


def _in_checkout(repo: Path, script: str, *args: str, data: str = "") -> dict:
    result = subprocess.run(
        [sys.executable, "-c", script, *args],
        input=data,
        cwd=repo,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _fresh_search(repo: Path) -> dict:
    # Use the public client in a new process with no generation or search cache.
    script = """
import json
from pathlib import Path
from mcp_server import ClientSearchOptions, open_client

with open_client(workspace_root=Path.cwd()) as client:
    found = {}
    for word in ("firsttoken", "secondtoken", "changedtoken"):
        result = client.search_code(ClientSearchOptions(
            query=word, source_type="history", history_repos=("owner/repo",),
            history_labels=("reflection",), include_source_metadata=True,
        ))
        assert result.index_unavailable is None and result.code is None, result
        found[word] = [hit.source_metadata["records"][0]["number"] for hit in result.results]
    print(json.dumps(found))
"""
    return _in_checkout(repo, script)


def test_registered_history_round_trip_and_rebuild(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, registry, repo_id, original, manager = runtime
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(registry.registry_path))
    monkeypatch.chdir(repo)
    synced = manager.sync_repository_index(repo_id, force_full=True)
    assert synced.action == "full_index", synced.error
    before = registry.get(repo_id)
    before_bytes = before.index_path.read_bytes()
    # The second checkout even has the same display name.
    another = repo.parent / "another"
    another.mkdir()
    other_id = registry.register_repository(str(_make_git_repo(another)))
    assert manager.sync_repository_index(other_id, force_full=True).action == "full_index"
    other_before = registry.get(other_id)
    issues = [_issue(11, "firsttoken"), _issue(12, "secondtoken")]
    # Load the installed console entry point, replacing only the GitHub fetch.
    ingest = """
import json
import sys
from importlib.metadata import distribution
from mcp_server.cli import history_commands

history_commands.fetch_github_issues = lambda options: json.load(sys.stdin)
distribution("index-it-mcp").entry_points["mcp-index"].load()()
"""
    args = ["history", "ingest", "--repo", "owner/repo"]
    payload = _in_checkout(repo, ingest, *args, data=json.dumps(issues))
    assert payload["stored_count"] == payload["fetched_count"] == 2
    assert payload["storage_surface"] == "registered_generation"
    assert _fresh_search(repo) == {"firsttoken": [11], "secondtoken": [12], "changedtoken": []}
    first = registry.get(repo_id)
    assert first.index_generation != before.index_generation
    assert payload["index_generation"] == first.index_generation
    assert not original.search_chunks_by_source_metadata(source_type="history")
    assert before.index_path.read_bytes() == before_bytes
    subdir = repo / "nested"
    subdir.mkdir()
    payload = _in_checkout(subdir, ingest, *args, data=json.dumps([_issue(11, "changedtoken")]))
    assert payload["stored_count"] == 1
    assert not (subdir / ".mcp-index/current.db").exists()
    expected = {"firsttoken": [], "secondtoken": [12], "changedtoken": [11]}
    assert _fresh_search(repo) == expected
    rebuilt = manager.sync_repository_index(repo_id, force_full=True)
    assert rebuilt.action == "full_index", rebuilt.error
    assert _fresh_search(repo) == expected
    store = manager._resolve_ctx(repo_id).sqlite_store
    hits = store.search_chunks_by_source_metadata(source_type="history", include_chunk_id=True)
    assert len(hits) == len({hit["chunk_id"] for hit in hits}) == 2
    assert "privatebody" not in str(hits) and "optinonly" not in str(hits)
    assert store.search_code_fts("changedtoken") and not store.search_code_fts("firsttoken")
    assert store.search_code_fts("hello")
    assert registry.get(other_id).index_generation == other_before.index_generation
    other = manager._resolve_ctx(other_id).sqlite_store
    assert not other.search_chunks_by_source_metadata(source_type="history")


def test_unregistered_history_uses_local_db_and_only_opted_in_learnings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "mcp_server.cli.history_commands.fetch_github_issues", lambda _: [_issue(4, "privatetitle")]
    )
    result = CliRunner().invoke(
        cli, ["history", "ingest", "--repo", "owner/repo", "--include-body-learnings"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["storage_surface"] == ".mcp-index/current.db"
    assert all(word not in result.output for word in ("privatetitle", "privatebody", "optinonly"))
    with closing(SQLiteStore(str(tmp_path / ".mcp-index/current.db"))) as store:
        hits = store.search_chunks_by_source_metadata(source_type="history")
        assert hits[0]["source_metadata"]["records"][0]["learnings"] == ["optinonly"]
        assert not store.search_code_fts("privatebody")


@pytest.mark.parametrize(
    "fault",
    ["missing_index", "sibling", "unregistered_during_fetch", "interrupted", "wrong_branch"],
)
def test_history_refusals_never_fall_back_or_claim_success(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    repo, registry, repo_id, original, manager = runtime
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(registry.registry_path))
    if fault != "missing_index":
        assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
    before = registry.get(repo_id)
    destination = repo
    if fault == "sibling":
        destination = repo.parent / "sibling"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(destination)],
            cwd=repo,
            check=True,
            capture_output=True,
            timeout=10,
        )
    if fault == "wrong_branch":
        subprocess.run(
            ["git", "switch", "-c", "other"], cwd=repo, check=True, capture_output=True, timeout=10
        )
    monkeypatch.chdir(destination)
    stages = []

    def checkpoint(self: GitAwareIndexManager, stage: str) -> None:
        stages.append(stage)
        if stage == "before_replacement":
            raise RuntimeError("publication interrupted")

    def fetch(_: object) -> list[dict]:
        if fault == "unregistered_during_fetch":
            assert registry.unregister(repo_id)
        if fault in {"missing_index", "sibling", "wrong_branch"}:
            pytest.fail("an unavailable checkout must be refused before fetching")
        return [_issue(99, "unpublishedtoken")]

    monkeypatch.setattr("mcp_server.cli.history_commands.fetch_github_issues", fetch)
    monkeypatch.setattr(GitAwareIndexManager, "_rebuild_checkpoint", checkpoint)
    result = CliRunner().invoke(cli, ["history", "ingest", "--repo", "owner/repo"])
    assert result.exit_code != 0
    assert "stored_count" not in result.output and "unpublishedtoken" not in result.output
    assert not original.search_chunks_by_source_metadata(source_type="history")
    if fault == "unregistered_during_fetch":
        assert registry.get(repo_id) is None
    else:
        after = registry.get(repo_id)
        assert before.index_generation == after.index_generation
        assert before.index_path == after.index_path
    if fault == "sibling":
        assert not (destination / ".mcp-index/current.db").exists()
    if fault == "interrupted":
        assert "before_replacement" in stages
        assert after.staleness_reason
        with closing(sqlite3.connect(before.index_path)) as conn:
            assert not conn.execute("SELECT 1 FROM code_chunks WHERE language='history'").fetchone()


@pytest.mark.parametrize("fault", ["store_down", "lost_collection", "settings"])
@pytest.mark.parametrize("has_vectors", [False, True])
def test_history_import_with_a_semantic_fault(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch, caplog, has_vectors: bool, fault: str
) -> None:
    repo, registry, repo_id, _original, manager = runtime
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(registry.registry_path))
    monkeypatch.setattr(
        "mcp_server.cli.history_commands.fetch_github_issues", lambda _: [_issue(7, "outagetoken")]
    )
    _build_semantic_fixture(runtime, monkeypatch)
    if not has_vectors:
        store = manager._resolve_ctx(repo_id).sqlite_store
        with store._get_connection() as connection:
            connection.execute("DELETE FROM semantic_points")
    before = registry.get(repo_id)

    # The command opens its own client; lend it this process's semantic owner.
    client = SimpleNamespace(repo_resolver=RepoResolver(registry, manager.store_registry))
    client.repo_resolver._index_manager = manager
    monkeypatch.setattr("mcp_server.client.open_client", lambda **_: nullcontext(client))

    def down(*_args, **_kwargs):
        raise ConnectionError("secret address")

    named = "vector store"
    if fault == "store_down":
        manager.dispatcher._semantic_registry.evict(repo_id)
        monkeypatch.setattr("mcp_server.utils.semantic_indexer.QdrantClient", down)
    elif fault == "lost_collection":
        ctx = manager._resolve_ctx(repo_id)
        with manager.dispatcher._semantic_registry.lease(repo_id, ctx=ctx) as published:
            published.qdrant.delete_collection(published.collection)
    monkeypatch.chdir(repo)

    def ingest():
        # Live logging empties CliRunner's output in the agent gate.
        with caplog.at_level("CRITICAL"):
            return CliRunner().invoke(cli, ["history", "ingest", "--repo", "owner/repo"])

    with monkeypatch.context() as patch:
        if fault == "settings":
            named = "SEMANTIC_PROFILES_JSON"
            patch.setattr(
                settings_module.get_settings(), "semantic_profiles_json", '{"secret address"'
            )
        result = ingest()

    after = registry.get(repo_id)
    assert after.staleness_reason is None
    if has_vectors:
        # Publishing without them would lose every vector for one import.
        assert result.exit_code == 1
        assert after.index_generation == before.index_generation
        assert "vectors of this index" in result.output
        assert named in result.output and "secret" not in result.output
        if fault == "lost_collection":
            # The index itself has no gap on record, so an ordinary sync is no help.
            assert "repository sync --force-full" in result.output
            assert manager.sync_repository_index(repo_id).action == "up_to_date"
            assert manager.sync_repository_index(repo_id, force_full=True).action == "full_index"
            assert ingest().exit_code == 0
    else:
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["stored_count"] == 1


def test_history_fetch_failure_redacts_raw_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)

    def fail(_: object) -> None:
        raise RuntimeError("privatebody and authentication details")

    monkeypatch.setattr("mcp_server.cli.history_commands.fetch_github_issues", fail)
    result = CliRunner().invoke(cli, ["history", "ingest", "--repo", "owner/repo"])
    assert result.exit_code != 0
    assert "privatebody" not in result.output and "stored_count" not in result.output
    assert not (tmp_path / ".mcp-index/current.db").exists()


def test_unregistered_destination_claimed_during_fetch_is_refused(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, registry, repo_id, original, _ = runtime
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(registry.registry_path))
    monkeypatch.chdir(repo)
    assert registry.unregister(repo_id)

    def fetch(_: object) -> list[dict]:
        assert registry.register_repository(str(repo)) == repo_id
        return [_issue(1, "unpublishedtoken")]

    monkeypatch.setattr("mcp_server.cli.history_commands.fetch_github_issues", fetch)
    result = CliRunner().invoke(cli, ["history", "ingest", "--repo", "owner/repo"])
    assert result.exit_code != 0 and "stored_count" not in result.output
    assert registry.get(repo_id) is not None
    assert not original.search_chunks_by_source_metadata(source_type="history")
