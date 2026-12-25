import sqlite3
import subprocess
from contextlib import closing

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
        ("stale_commit", "old", True),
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
    checks = [c for c in run_preflight().checks if "readiness is missing_index." in c.message]
    assert [c.command for c in checks] == [indexing_disabled_message(checkout)]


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
