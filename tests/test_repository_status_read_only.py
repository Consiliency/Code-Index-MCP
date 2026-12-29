"""`repository status` only looks, and artifact health follows real readiness."""

import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.artifacts.multi_repo_artifact_coordinator import MultiRepoArtifactCoordinator
from mcp_server.cli.repository_commands import repository
from mcp_server.health import repository_readiness
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch, capsys) -> SimpleNamespace:
    """A registered repository without an index. conftest isolates the registry."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    (path / "README.md").write_text("status fixture\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "first")
    monkeypatch.setattr(
        repository_readiness,
        "_current_semantic_profile",
        lambda: SimpleNamespace(
            profile_id="oss_high",
            compatibility_fingerprint="fingerprint-1",
            vector_dimension=8,
            build_metadata={"collection_name": "status_fixture"},
        ),
    )
    registry = RepositoryRegistry()
    repo_id = registry.register_repository(str(path))
    return SimpleNamespace(
        path=path,
        id=repo_id,
        registry=registry,
        index=path / ".mcp-index" / "current.db",
        capsys=capsys,
    )


def _write_index(repo: SimpleNamespace, *, populated: bool = True) -> None:
    repo.index.parent.mkdir(exist_ok=True)
    store = SQLiteStore(str(repo.index))
    if populated:
        source = repo.path / "README.md"
        row = store.ensure_repository_row(repo.path, name="repo")
        store.store_file(row, path=source, relative_path="README.md", language="markdown")
    store.close()


def _publish(repo: SimpleNamespace) -> None:
    _write_index(repo)
    repo.registry.update_indexed_commit(repo.id, _git(repo.path, "rev-parse", "HEAD"), "main")


def _files(repo: SimpleNamespace) -> dict[str, bytes]:
    # Any reader of a WAL database may create its empty -wal and -shm files.
    return {
        str(path.relative_to(repo.path)): path.read_bytes() if path.is_file() else b""
        for path in repo.path.rglob("*")
        if ".git" not in path.parts and not path.name.endswith(("-wal", "-shm"))
    }


def _status(repo: SimpleNamespace) -> str:
    # Not CliRunner: live logging (``-o log_cli=true``) resets sys.stdout and loses its output.
    repo.capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        repository.main(["status", "--repo-id", repo.id], prog_name="repository")
    out, err = repo.capsys.readouterr()
    assert exited.value.code in (0, None), out + err
    return out


def test_status_of_an_unindexed_repository_creates_nothing(repo, monkeypatch):
    before = _files(repo)

    for _ in range(2):
        output = _status(repo)
        assert "Readiness: missing_index" in output
        assert "No index found" in output

    assert _files(repo) == before
    assert not repo.index.parent.exists()

    # The artifact commands therefore still see a repository without an index.
    downloads = []
    downloader = "mcp_server.artifacts.multi_repo_artifact_coordinator.IndexArtifactDownloader"
    monkeypatch.setattr(f"{downloader}._detect_repository", lambda *args, **kwargs: "owner/repo")
    monkeypatch.setattr(
        f"{downloader}.download_latest",
        lambda self, **kwargs: downloads.append(kwargs["repo_id"])
        or SimpleNamespace(artifact={}, installed_items=[]),
    )
    coordinator = MultiRepoArtifactCoordinator()
    coordinator.fetch_workspace([repo.id])
    assert downloads == [repo.id]
    (reconciled,) = coordinator.reconcile_workspace([repo.id])
    assert reconciled.details["artifact_health"] == "missing"


@pytest.mark.parametrize(
    ("content", "state"), [(b"", "missing_schema"), (b"not a database" * 99, "corrupt_sqlite")]
)
def test_status_does_not_repair_or_hide_a_damaged_index(repo, content, state):
    repo.index.parent.mkdir()
    repo.index.write_bytes(content)

    assert f"Readiness: {state}" in _status(repo)
    assert repo.index.read_bytes() == content


def test_status_reads_an_index_without_migrating_it(repo):
    _publish(repo)
    output = _status(repo)
    assert "Readiness: ready" in output
    assert "Semantic Evidence:" in output

    # An older layout: opening the store for writing would add the table back.
    with closing(sqlite3.connect(repo.index)) as conn:
        conn.execute("DROP TABLE semantic_points")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = _files(repo)

    assert "Semantic readiness: enrichment_unavailable" in _status(repo)
    assert _files(repo) == before


def test_status_reports_a_locked_index_and_recovers(repo, monkeypatch):
    _publish(repo)
    before = repo.index.read_bytes()
    connect = sqlite3.connect
    # Do not wait the default five seconds for each reader.
    monkeypatch.setattr(
        sqlite3, "connect", lambda *args, **kwargs: connect(*args, **{"timeout": 0.05, **kwargs})
    )

    with closing(connect(repo.index, isolation_level=None)) as owner:
        owner.execute("PRAGMA locking_mode = EXCLUSIVE")
        owner.execute("BEGIN EXCLUSIVE")
        output = _status(repo)
        owner.execute("ROLLBACK")

    assert "Readiness: index_locked" in output
    assert "Readiness: ready" in _status(repo)
    assert repo.index.read_bytes() == before


def test_status_works_beside_a_running_writer(repo):
    _publish(repo)

    with closing(sqlite3.connect(repo.index, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE written_by_the_other_process (id INTEGER)")
        output = _status(repo)
        writer.execute("COMMIT")

    assert "Readiness: ready" in output
    assert "Semantic Evidence:" in output


def test_read_only_store_never_creates_or_writes(tmp_path: Path):
    path = tmp_path / "index.db"
    missing = SQLiteStore(str(path), read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        missing.get_semantic_readiness_evidence("oss_high")
    assert not path.exists()

    SQLiteStore(str(path)).close()
    store = SQLiteStore(str(path), read_only=True)
    assert store.get_semantic_readiness_evidence("oss_high")["total_chunks"] == 0
    with pytest.raises(Exception, match="readonly database"):
        store.ensure_repository_row(tmp_path, name="repo")


@pytest.mark.parametrize(
    ("damage", "health"),
    [
        (None, "ready"),
        ("empty", "index_empty"),
        ("zero_bytes", "missing_schema"),
        ("no_provenance", "missing_provenance"),
    ],
)
def test_reconcile_records_ready_only_for_a_ready_index(repo, damage, health):
    if damage is None:
        _publish(repo)
    elif damage == "zero_bytes":
        repo.index.parent.mkdir()
        repo.index.touch()
    else:
        _write_index(repo, populated=damage != "empty")

    (result,) = MultiRepoArtifactCoordinator().reconcile_workspace([repo.id])

    assert result.details["artifact_health"] == health
    assert repo.registry.get(repo.id).artifact_health == health
