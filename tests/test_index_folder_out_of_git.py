"""The index folder stays out of Git without touching the user's own files."""

import asyncio
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.artifacts.artifact_download import IndexArtifactDownloader
from mcp_server.artifacts.commit_artifacts import CommitArtifactManager
from mcp_server.cli import history_commands
from mcp_server.cli.preflight_commands import run_preflight
from mcp_server.cli.repository_commands import repository
from mcp_server.config.index_folder import keep_out_of_git
from mcp_server.indexing.lock_registry import lock_registry
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.store_registry import StoreRegistry

UNTRACK = "git rm -r --cached .mcp-index"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch, capsys):
    """A checkout without any ignore rules. conftest isolates the registry."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    (path / "app.py").write_text("first_marker = 1\n")
    _git(path, "add", "app.py")
    _git(path, "commit", "-q", "-m", "first")
    monkeypatch.chdir(path)

    def run(*args, code=0):
        # Not CliRunner: live logging resets sys.stdout and loses its output.
        capsys.readouterr()
        with pytest.raises(SystemExit) as exited:
            repository.main(list(args), prog_name="repository")
        out, err = capsys.readouterr()
        assert (exited.value.code or 0) == code, out + err
        return out + err

    return SimpleNamespace(path=path, run=run, ignore=path / ".mcp-index" / ".gitignore")


def _commit_all(repo) -> None:
    _git(repo.path, "add", "-A")
    _git(repo.path, "commit", "-q", "-m", "all")


def test_nothing_of_a_new_index_can_be_committed(repo):
    repo.run("register", ".")
    repo.run("sync")
    assert repo.ignore.read_text() == "*\n"
    assert _git(repo.path, "status", "--porcelain", "--untracked-files=all") == ""
    assert not (repo.path / ".gitignore").exists()

    (repo.path / "more.py").write_text("second_marker = 1\n")
    _commit_all(repo)
    assert _git(repo.path, "ls-files").split() == ["app.py", "more.py"]
    assert "✓ Indexed" in repo.run("sync")
    assert UNTRACK not in repo.run("sync")


def test_an_existing_index_folder_gets_the_file_at_the_next_sync(repo):
    repo.run("register", ".")
    repo.run("sync")
    repo.ignore.unlink(missing_ok=True)
    assert "already up to date" in repo.run("sync")
    assert repo.ignore.read_text() == "*\n"


def test_a_file_of_the_user_is_kept(repo):
    repo.ignore.parent.mkdir()
    repo.ignore.write_text("!README.md\n")
    repo.run("register", ".")
    repo.run("sync")
    assert repo.ignore.read_text() == "!README.md\n"


@pytest.mark.parametrize(
    "kind", ["linked folder", "dangling file", "other folder", "read-only", "missing"]
)
def test_only_a_missing_file_in_the_real_folder_is_written(tmp_path, kind):
    folder, elsewhere = tmp_path / ".mcp-index", tmp_path / "elsewhere"
    elsewhere.mkdir()
    if kind == "linked folder":
        folder.symlink_to(elsewhere)
    elif kind == "dangling file":
        folder.mkdir()
        (folder / ".gitignore").symlink_to(elsewhere / "target")
    elif kind == "other folder":
        folder = elsewhere
    elif kind == "read-only":
        folder.mkdir()
        folder.chmod(0o500)
    keep_out_of_git(folder)
    assert folder.exists() == (kind != "missing")
    assert list(elsewhere.iterdir()) == []
    if kind == "read-only":
        folder.chmod(0o700)


def test_register_covers_a_folder_that_exists_and_creates_none(repo):
    repo.run("register", ".")
    assert not repo.ignore.parent.exists()
    repo.ignore.parent.mkdir()  # As the Docker launcher does for its registry.
    repo.run("register", ".")
    assert repo.ignore.read_text() == "*\n"


def test_the_file_is_there_before_the_first_index_file(tmp_path):
    with lock_registry.acquire("repo", repo_path=tmp_path):
        assert (tmp_path / ".mcp-index" / ".gitignore").read_text() == "*\n"
    assert not (tmp_path / ".gitignore").exists()


def test_history_import_writes_the_file(repo):
    history_commands._store_local(RepositoryRegistry(), repo.path, [])
    assert repo.ignore.read_text() == "*\n"


def test_a_downloaded_index_gets_the_file(repo, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    with closing(sqlite3.connect(source / "current.db")) as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    downloader = IndexArtifactDownloader(repo="owner/repo")
    installed = downloader.install_indexes(source, index_location=repo.ignore.parent)
    assert repo.ignore.read_text() == "*\n"
    assert not any(".gitignore" in path for path in installed)


def test_the_startup_index_leaves_the_users_ignore_file_alone(repo, monkeypatch):
    from mcp_server.cli import stdio_runner

    class Stop(Exception):
        pass

    def stop(*_args, **_kwargs):
        raise Stop

    (repo.path / ".gitignore").write_text("*.pyc\n")
    monkeypatch.setattr(stdio_runner, "SQLiteStore", stop)
    asyncio.run(stdio_runner.initialize_services())
    monkeypatch.setattr(stdio_runner, "initialization_error", None)
    assert (repo.path / ".gitignore").read_text() == "*.pyc\n"
    assert repo.ignore.read_text() == "*\n"


def test_opening_an_index_whose_folder_is_gone_writes_the_file(repo):
    """The store recreates the folder of a staged index, one level deeper."""
    repo.run("register", ".")
    repo.run("sync")
    [info] = RepositoryRegistry().list_all()
    assert Path(info.index_path).parent.name == "generations"
    shutil.rmtree(repo.path / ".mcp-index")
    stores = StoreRegistry(RepositoryRegistry())
    try:
        stores.get(info.repository_id)
        assert Path(info.index_path).exists()
        assert repo.ignore.read_text() == "*\n"
        assert _git(repo.path, "status", "--porcelain", "--untracked-files=all") == ""
    finally:
        stores.shutdown()


def test_a_tracked_file_that_is_not_checked_out_is_not_replaced(repo):
    """A sparse checkout can leave the folder out; a new file there would be an edit."""
    repo.ignore.parent.mkdir()
    repo.ignore.write_text("*.db\n")
    (repo.path / "sub").mkdir()
    (repo.path / "sub" / "b.py").write_text("second_marker = 1\n")
    _commit_all(repo)
    _git(repo.path, "sparse-checkout", "set", "--cone", "sub")
    assert not repo.ignore.exists()
    repo.run("register", ".")
    for _ in range(2):
        repo.run("sync")
        assert not repo.ignore.exists()
        assert _git(repo.path, "status", "--porcelain", "--untracked-files=no") == ""
        # The rules of the tracked file apply although it is not on disk.
        assert ".db\n" not in _git(repo.path, "status", "--porcelain", "-uall") + "\n"


def test_git_is_asked_only_while_the_file_is_missing(repo, monkeypatch):
    repo.ignore.parent.mkdir()
    calls = []
    run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a) or run(*a, **k))
    keep_out_of_git(repo.ignore.parent)
    assert repo.ignore.exists() and len(calls) == 1
    keep_out_of_git(repo.ignore.parent)
    assert len(calls) == 1


def test_the_checksum_of_an_archive_does_not_depend_on_the_file(tmp_path):
    folder = tmp_path / ".mcp-index"
    folder.mkdir()
    (folder / "current.db").write_bytes(b"index")
    manager = CommitArtifactManager(str(tmp_path / "artifacts"))
    before = manager._compute_tree_checksum(folder)
    keep_out_of_git(folder)
    assert (folder / ".gitignore").exists()
    assert manager._compute_tree_checksum(folder) == before
    manager._copy_index_files(folder, tmp_path / "artifacts")
    assert not (tmp_path / "artifacts" / ".gitignore").exists()


def test_a_tracked_index_is_reported_once_and_left_alone(repo, monkeypatch):
    repo.ignore.parent.mkdir()
    (repo.path / ".mcp-index" / "old.db").write_bytes(b"old")
    _commit_all(repo)
    listing = _git(repo.path, "ls-files", "--stage")

    for output in (repo.run("register", "."), repo.run("sync"), repo.run("sync", "--all")):
        assert output.count(UNTRACK) == 1
        assert "1 file" in output

    # From a subfolder too, where the command would not find the path.
    (repo.path / "sub").mkdir()
    monkeypatch.chdir(repo.path / "sub")
    messages = [check for check in run_preflight().checks if UNTRACK in (check.command or "")]
    assert len(messages) == 1
    assert str(repo.path) in messages[0].message
    assert _git(repo.path, "ls-files", "--stage") == listing

    # A refused sync says so as well: the tracked files can be the reason.
    (repo.path / ".mcp-index" / "old.db").write_bytes(b"new")
    assert repo.run("sync", code=1).count(UNTRACK) == 1

    monkeypatch.chdir(repo.path)
    _git(repo.path, *UNTRACK.split()[1:])
    _git(repo.path, "commit", "-q", "-m", "stop tracking")
    assert UNTRACK not in repo.run("sync")
    assert (repo.path / ".mcp-index" / "old.db").exists()


def test_the_readme_of_the_index_kit_is_no_reason_for_the_message(repo):
    repo.ignore.parent.mkdir()
    (repo.path / ".mcp-index" / "README.md").write_text("About this folder\n")
    _commit_all(repo)
    assert UNTRACK not in repo.run("register", ".")
    assert UNTRACK not in repo.run("sync")
    assert _git(repo.path, "status", "--porcelain", "--untracked-files=all") == ""
