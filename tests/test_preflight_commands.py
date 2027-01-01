import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from mcp_server.cli.preflight_commands import PreflightResult, preflight, run_preflight
from mcp_server.cli.repository_commands import repository as repository_cli
from mcp_server.config.index_config import INDEX_CONFIG_NAME, indexing_disabled_message
from mcp_server.config.settings import get_settings
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadiness,
    RepositoryReadinessState,
)
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.index_discovery import IndexDiscovery

SCHEMA = str(SQLiteStore.SCHEMA_VERSION)
SYNC = "mcp-index repository sync --force-full"
PREFLIGHT = "mcp_server.cli.preflight_commands"


class _NoRegisteredRepo:
    def get_repository_by_path(self, path):
        return None


def test_preflight_reports_ready_state(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands.run_preflight",
        lambda: PreflightResult(status="ready", checks=[]),
    )

    result = runner.invoke(preflight)

    assert result.exit_code == 0
    assert "Preflight ready" in result.output


def test_preflight_warns_when_behind_remote(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_git_ref_info",
        lambda: {"head": "abc", "branch": "main"},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_artifact_identity",
        lambda: {"commit": "abc"},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_upstream_ref",
        lambda: "origin/main",
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_ahead_behind",
        lambda upstream: (0, 5),
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._verify_local_index_restored",
        lambda: True,
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_local_drift",
        lambda: (
            type("Detector", (), {"should_use_incremental": lambda self, changes: True})(),
            [],
        ),
    )
    monkeypatch.setattr("mcp_server.cli.preflight_commands.RepositoryRegistry", _NoRegisteredRepo)

    result = runner.invoke(preflight)

    assert result.exit_code == 0
    assert "behind origin/main by 5 commit(s)" in result.output
    assert "git pull --rebase" in result.output


def test_preflight_warns_when_runtime_files_missing(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_git_ref_info",
        lambda: {"head": "abc", "branch": "main"},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_artifact_identity",
        lambda: {"commit": None},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_upstream_ref",
        lambda: None,
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._verify_local_index_restored",
        lambda: False,
    )
    monkeypatch.setattr("mcp_server.cli.preflight_commands.RepositoryRegistry", _NoRegisteredRepo)

    result = runner.invoke(preflight)

    assert result.exit_code == 0
    assert "Local runtime index files are missing" in result.output
    assert "mcp-index artifact pull --latest" in result.output


def test_preflight_warns_when_artifact_differs_from_head(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_git_ref_info",
        lambda: {"head": "head123", "branch": "main"},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_artifact_identity",
        lambda: {"commit": "artifact123"},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_upstream_ref",
        lambda: None,
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._verify_local_index_restored",
        lambda: True,
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_local_drift",
        lambda: (
            type("Detector", (), {"should_use_incremental": lambda self, changes: True})(),
            [],
        ),
    )
    monkeypatch.setattr("mcp_server.cli.preflight_commands.RepositoryRegistry", _NoRegisteredRepo)

    result = runner.invoke(preflight)

    assert result.exit_code == 0
    assert "Restored artifact commit differs from local HEAD" in result.output
    assert "mcp-index artifact sync" in result.output


def test_preflight_points_large_drift_at_the_supported_rebuild(monkeypatch):
    module = "mcp_server.cli.preflight_commands"
    detector = type("Detector", (), {"should_use_incremental": lambda self, changes: False})()
    monkeypatch.setattr(f"{module}._get_git_ref_info", lambda: {"head": "abc", "branch": "main"})
    monkeypatch.setattr(f"{module}._get_artifact_identity", lambda: {"commit": "abc"})
    monkeypatch.setattr(f"{module}._get_upstream_ref", lambda: None)
    monkeypatch.setattr(f"{module}._verify_local_index_restored", lambda: True)
    monkeypatch.setattr(f"{module}._get_local_drift", lambda: (detector, [object()]))
    monkeypatch.setattr(f"{module}.RepositoryRegistry", _NoRegisteredRepo)

    result = CliRunner().invoke(preflight)

    assert "mcp-index repository sync --force-full" in result.output
    assert "index rebuild" not in result.output


def test_preflight_handles_no_remote(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_git_ref_info",
        lambda: {"head": "abc", "branch": "main"},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_artifact_identity",
        lambda: {"commit": "abc"},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_upstream_ref",
        lambda: None,
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._verify_local_index_restored",
        lambda: True,
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_local_drift",
        lambda: (
            type("Detector", (), {"should_use_incremental": lambda self, changes: True})(),
            [],
        ),
    )
    monkeypatch.setattr("mcp_server.cli.preflight_commands.RepositoryRegistry", _NoRegisteredRepo)

    result = runner.invoke(preflight)

    assert result.exit_code == 0
    assert "No upstream remote is configured" in result.output


def test_preflight_warns_when_registered_repo_index_is_empty(monkeypatch):
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_git_ref_info",
        lambda: {"head": "abc", "branch": "main"},
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_artifact_identity",
        lambda: {"commit": "abc"},
    )
    monkeypatch.setattr("mcp_server.cli.preflight_commands._get_upstream_ref", lambda: None)
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._verify_local_index_restored",
        lambda: True,
    )
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands._get_local_drift",
        lambda: (
            type("Detector", (), {"should_use_incremental": lambda self, changes: True})(),
            [],
        ),
    )

    class FakeRegistry:
        def get_repository_by_path(self, path):
            return object()

    readiness = type(
        "Readiness",
        (),
        {
            "ready": False,
            "state": type("State", (), {"value": "index_empty"})(),
            "remediation": "Run reindex to populate the repository index.",
        },
    )()
    monkeypatch.setattr("mcp_server.cli.preflight_commands.RepositoryRegistry", FakeRegistry)
    monkeypatch.setattr(
        "mcp_server.cli.preflight_commands.ReadinessClassifier.classify_registered",
        lambda repo_info, requested_path=None: readiness,
    )

    result = run_preflight()

    assert result.status == "warning"
    assert any("readiness is index_empty" in check.message for check in result.checks)


def _printed(capsys):
    """Run the command. CliRunner misses the output when pytest's live logging is on."""
    capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        preflight.main([], prog_name="preflight")
    assert exited.value.code == 0
    return capsys.readouterr().out


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A Git checkout with its own registry, as the current folder."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ["init", "-qb", "main"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "Test"],
        ["commit", "-q", "--allow-empty", "-m", "first"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(tmp_path / "registry.json"))
    monkeypatch.setenv("MCP_INDEX_PATHS", ".mcp-index")
    monkeypatch.delenv("INDEX_SCHEMA_VERSION", raising=False)
    monkeypatch.setattr("mcp_server.config.settings._settings", None)
    return repo


def _index(repo, schema, name="current.db"):
    path = repo / ".mcp-index" / name
    path.parent.mkdir(exist_ok=True)
    SQLiteStore(str(path)).close()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version (version, description) VALUES (?, 'x')", (schema,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return path


def _files(repo):
    return {path.name: path.read_bytes() for path in (repo / ".mcp-index").iterdir()}


def _startup_accepts(repo):
    settings = get_settings()
    return bool(
        IndexDiscovery(repo).get_local_index_path(
            requested_schema_version=settings.index_schema_version,
            strict_compatibility=settings.strict_index_compatibility,
        )
    )


@pytest.mark.parametrize("name", ["current.db", "code_index.db"])
@pytest.mark.parametrize("schema", ["2", "5", "99"])
def test_preflight_reports_an_index_that_startup_refuses(checkout, schema, name, capsys):
    _index(checkout, schema, name)
    before = _files(checkout)

    output = _printed(capsys)

    assert "Preflight status: warning" in output
    assert f"{name} at startup: it has index schema {schema}, and schema {SCHEMA}" in output
    assert f"mcp-index repository register . && {SYNC}" in output
    assert _files(checkout) == before, "Preflight only reads"
    assert not _startup_accepts(checkout)


@pytest.mark.parametrize("other", [None, "5"])
def test_preflight_accepts_an_index_that_startup_accepts(checkout, other):
    _index(checkout, SCHEMA)
    if other:
        _index(checkout, other, "code_index.db")
    result = run_preflight()
    assert result.status == "ready", result.checks
    assert _startup_accepts(checkout)


def test_preflight_uses_the_schema_that_is_configured_for_startup(checkout, monkeypatch, capsys):
    _index(checkout, SCHEMA)
    monkeypatch.setenv("INDEX_SCHEMA_VERSION", "2")
    output = _printed(capsys)
    assert f"it has index schema {SCHEMA}, and schema 2 is required" in output
    assert "\n   Next: unset INDEX_SCHEMA_VERSION\n" in output and SYNC not in output
    assert not _startup_accepts(checkout)


def test_preflight_reports_a_registered_repository_that_is_not_ready(checkout, capsys):
    RepositoryRegistry().register_repository(str(checkout))
    advice = f"\n   Next: {SYNC}\n"
    assert f"Registered repository readiness is missing_index.{advice}" in _printed(capsys)

    path = _index(checkout, SCHEMA)
    assert f"Registered repository readiness is index_empty.{advice}" in _printed(capsys)

    path.write_bytes(b"not a database" * 100)
    assert f"Registered repository readiness is corrupt_sqlite.{advice}" in _printed(capsys)

    path.unlink()
    _index(checkout, "2")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE chunk_summaries")
        conn.commit()
    output = _printed(capsys)
    assert f"Registered repository readiness is missing_schema.{advice}" in output
    assert "at startup" not in output


@pytest.mark.parametrize("folder", [".", "sub"])
def test_preflight_after_a_sync_finds_nothing_missing(checkout, monkeypatch, capsys, folder):
    """A sync stores its index as a generation, not as ``.mcp-index/current.db``."""
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    (checkout / "sub").mkdir()
    (checkout / "sub" / "app.py").write_text("marker = 1\n")
    for args in (["add", "sub"], ["commit", "-qm", "code"]):
        subprocess.run(["git", *args], cwd=checkout, check=True)
    registry = RepositoryRegistry()
    repo_id = registry.register_repository(str(checkout))
    with pytest.raises(SystemExit) as exited:
        repository_cli.main(["sync"], prog_name="repository")
    assert not exited.value.code
    index = Path(RepositoryRegistry().get_repository(repo_id).index_path)
    assert index.parent.name == "generations"

    monkeypatch.chdir(checkout / folder)
    output = _printed(capsys)
    assert "Preflight status: ready" in output and "⚠️" not in output

    index.unlink()
    output = _printed(capsys)
    assert "Local runtime index files are missing." in output
    assert "Registered repository readiness is missing_index." in output


@pytest.mark.parametrize("kind", ["submodule", "clone"])
def test_preflight_does_not_count_the_index_of_a_surrounding_repository(
    checkout, tmp_path, monkeypatch, capsys, kind
):
    """The registry finds the outer repository for every folder in it."""
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    source = tmp_path / "source"
    subprocess.run(["git", "clone", "-q", str(checkout), str(source)], check=True)
    if kind == "submodule":
        add = ["-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "inner"]
        subprocess.run(["git", *add], cwd=checkout, check=True, capture_output=True)
    else:
        subprocess.run(["git", "clone", "-q", str(source), "inner"], cwd=checkout, check=True)
        (checkout / ".gitignore").write_text("inner/\n")
    (checkout / "app.py").write_text("marker = 1\n")
    for args in (["add", "app.py"], ["commit", "-qam", "code"]):
        subprocess.run(["git", *args], cwd=checkout, check=True)
    RepositoryRegistry().register_repository(str(checkout))
    with pytest.raises(SystemExit) as exited:
        repository_cli.main(["sync"], prog_name="repository")
    assert not exited.value.code
    assert "Local runtime index files are missing." not in _printed(capsys)

    monkeypatch.chdir(checkout / "inner")
    output = _printed(capsys)
    assert "Preflight status: warning" in output
    assert "Local runtime index files are missing." in output


def test_preflight_does_not_call_an_upgradable_registered_index_refused(checkout, capsys):
    """The server upgrades a registered index when it opens it."""
    RepositoryRegistry().register_repository(str(checkout))
    path = _index(checkout, "5")
    assert "at startup" not in _printed(capsys)
    SQLiteStore(str(path)).close()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (int(SCHEMA),)


@pytest.mark.parametrize(
    "state, indexed, rebuild",
    [
        ("missing_provenance", None, True),
        ("scheme_mismatch", "old", True),
        ("stale_commit", "old", False),  # an ordinary sync comes first
        ("stale_commit", "head", False),  # tracked edits
        ("wrong_branch", "head", False),
        ("index_locked", "head", False),
        ("index_rebuilding", "old", False),
    ],
)
def test_preflight_advises_a_rebuild_only_where_it_helps(
    checkout, monkeypatch, state, indexed, rebuild
):
    RepositoryRegistry().register_repository(str(checkout))
    readiness = RepositoryReadiness(
        state=RepositoryReadinessState(state),
        current_commit="head",
        last_indexed_commit=indexed,
        remediation="The shared advice.",
    )
    monkeypatch.setattr(
        ReadinessClassifier, "classify_registered", lambda *args, **kwargs: readiness
    )
    checks = [c for c in run_preflight().checks if f"readiness is {state}." in c.message]
    assert [c.command for c in checks] == [SYNC if rebuild else "The shared advice."]


def test_preflight_does_not_advise_a_rebuild_while_indexing_is_disabled(checkout):
    RepositoryRegistry().register_repository(str(checkout))
    (checkout / INDEX_CONFIG_NAME).write_text('{"enabled": false}')
    checks = run_preflight().checks
    for message in ("readiness is missing_index.", "index files are missing."):
        assert [c.command for c in checks if message in c.message] == [
            indexing_disabled_message(checkout)
        ]
    assert not any("mcp-index artifact" in (c.command or "") for c in checks)


def _restored_artifact(monkeypatch, *, incremental=True):
    """An artifact of an older commit is installed in the checkout."""
    drift = (Mock(should_use_incremental=Mock(return_value=incremental)), ["a.py"])
    for name, value in (
        ("_verify_local_index_restored", True),
        ("_get_artifact_identity", {"commit": "older"}),
        ("_get_local_drift", drift),
    ):
        monkeypatch.setattr(f"{PREFLIGHT}.{name}", Mock(return_value=value))


def _artifact_advice():
    checks = run_preflight().checks
    found = [
        check.command
        for message in ("differs from local HEAD", "has drift")
        for check in checks
        if message in check.message
    ]
    assert len(found) == 2
    return found


@pytest.mark.parametrize("incremental", [True, False])
@pytest.mark.parametrize(
    "obstacle, advice",
    [
        ("off", 'Indexing is disabled by "enabled": false'),
        ("edits", "Commit or discard tracked edits"),
        ("branch", "Switch to the tracked branch"),
        ("detached", "Restore the registered Git checkout"),
        ("files", "The last build stopped because a_plugin could not parse 6 of its 6 files"),
    ],
)
def test_preflight_names_what_keeps_an_artifact_sync_from_running(
    checkout, monkeypatch, obstacle, advice, incremental
):
    registry = RepositoryRegistry()
    repo_id = registry.register_repository(str(checkout))
    _restored_artifact(monkeypatch, incremental=incremental)
    assert _artifact_advice() == ["mcp-index artifact sync", _artifact_advice()[1]]
    assert _artifact_advice()[1] == ("mcp-index artifact sync" if incremental else SYNC)

    if obstacle == "off":
        (checkout / INDEX_CONFIG_NAME).write_text('{"enabled": false}')
    elif obstacle == "edits":
        _tracked_edit(checkout)
    elif obstacle == "files":
        registry.update_staleness_reason(repo_id, "partial_index_failure")
        error = "a_plugin could not parse 6 of its 6 files (at most 5 may be published)"
        registry.update_last_sync_error(repo_id, error)
    else:
        how = ["-qc", "other"] if obstacle == "branch" else ["-q", "--detach"]
        subprocess.run(["git", "switch", *how], cwd=checkout, check=True)
    assert all(command.startswith(advice) for command in _artifact_advice())


def test_preflight_suggests_artifacts_where_nothing_is_in_the_way(checkout):
    def suggestion():
        checks = run_preflight().checks
        return [c.command for c in checks if "index files are missing." in c.message]

    pull = ["mcp-index artifact pull --latest"]
    config = checkout / INDEX_CONFIG_NAME
    config.write_text('{"enabled": false}')
    assert suggestion() == pull  # It may be installed in a folder that is not registered.
    RepositoryRegistry().register_repository(str(checkout))
    assert suggestion() == [indexing_disabled_message(checkout)]
    config.unlink()
    assert suggestion() == pull


def test_preflight_says_when_it_could_not_check_the_index(checkout, monkeypatch):
    (checkout.parent / "registry.json").write_text("not json")
    result = run_preflight()
    assert result.status == "warning"
    assert any("could not be checked (JSONDecodeError)" in c.message for c in result.checks)


EDITS = "Commit or discard tracked edits, then run: "


def _tracked_edit(repo):
    (repo / "a.py").write_text("a = 1\n")
    for args in (["add", "a.py"], ["commit", "-qm", "second"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / "a.py").write_text("a = 2\n")


def test_preflight_names_tracked_edits_before_a_rebuild(checkout, monkeypatch, capsys):
    """The rebuild is refused while there are any."""
    _index(checkout, "2")
    _tracked_edit(checkout)
    assert f"\n   Next: {EDITS}mcp-index repository register . && {SYNC}\n" in _printed(capsys)

    RepositoryRegistry().register_repository(str(checkout))
    with pytest.raises(SystemExit) as refused:
        repository_cli.main(["sync", "--force-full"], prog_name="repository")
    captured = capsys.readouterr()
    assert refused.value.code == 1 and "tracked edits" in captured.out + captured.err
    output = _printed(capsys)
    assert f"\n   Next: {EDITS}{SYNC}\n" in output and f"\n   Next: {SYNC}\n" not in output


@pytest.mark.parametrize("strict", ["true", "false"])
@pytest.mark.parametrize("content", [b"not a database" * 100, b""], ids=["damaged", "empty"])
def test_preflight_reports_a_damaged_unregistered_index(
    checkout, monkeypatch, capsys, content, strict
):
    monkeypatch.setenv("STRICT_INDEX_COMPATIBILITY", strict)
    path = _index(checkout, SCHEMA)
    path.write_bytes(content)
    before = _files(checkout)
    output = _printed(capsys)
    assert "Preflight status: warning" in output
    assert "cannot use .mcp-index/current.db at startup: it is damaged or no index" in output
    assert f"\n   Next: mcp-index repository register . && {SYNC}\n" in output
    assert _files(checkout) == before, "Preflight only reads"
    assert not _startup_accepts(checkout)

    _index(checkout, SCHEMA, "code_index.db")
    assert "at startup" not in _printed(capsys)


@pytest.mark.parametrize("schema, reported", [(SCHEMA, False), ("2", True)])
def test_preflight_looks_where_startup_looks(checkout, monkeypatch, capsys, schema, reported):
    """A good index in another folder of MCP_INDEX_PATHS is used in place of an old one."""
    _index(checkout, "2")
    monkeypatch.setenv("MCP_INDEX_PATHS", ".mcp-index:alt")
    (checkout / "alt").mkdir()
    (checkout / ".mcp-index" / "../alt/code_index.db").write_bytes(
        _index(checkout, schema, "other.db").read_bytes()
    )
    assert ("The gateway refuses .mcp-index/current.db" in _printed(capsys)) is reported
    assert _startup_accepts(checkout) is not reported


def test_preflight_survives_a_restored_commit_that_is_not_here(checkout, capsys):
    """For example an archive of a commit that was never fetched."""
    _index(checkout, SCHEMA)
    metadata = checkout / ".mcp-index" / "artifact-metadata.json"
    metadata.write_text(json.dumps({"commit": "1" * 40}))
    output = _printed(capsys)
    assert "Preflight status: warning" in output
    assert "Restored artifact commit differs from local HEAD" in output
    assert "could not be compared" in output
