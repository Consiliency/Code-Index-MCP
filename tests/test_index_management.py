"""Tests for semantic index management CLI surfaces."""

import errno
import os
import shutil
import signal
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from mcp_server.cli.index_management import index
from mcp_server.storage.sqlite_store import SQLiteStore


class _FakeReport:
    def __init__(self, *, overall_ready: bool, strict_mode: bool):
        self.overall_ready = overall_ready
        self.strict_mode = strict_mode
        self.can_write_semantic_vectors = overall_ready
        self.profiles = SimpleNamespace(status=SimpleNamespace(value="ready"), message="ok")
        self.enrichment = SimpleNamespace(status=SimpleNamespace(value="ready"), message="ok")
        self.embedding = SimpleNamespace(
            status=SimpleNamespace(value="ready" if overall_ready else "misconfigured"),
            message="ok" if overall_ready else "Embedding dimension mismatch",
        )
        self.qdrant = SimpleNamespace(status=SimpleNamespace(value="ready"), message="ok")
        self.collection = SimpleNamespace(
            status=SimpleNamespace(value="ready" if overall_ready else "misconfigured"),
            message="ok" if overall_ready else "collection mismatch",
        )
        self.blocker = (
            None
            if overall_ready
            else SimpleNamespace(
                code="embedding_dimension_mismatch",
                message="Embedding dimension mismatch",
                remediation=["Repair embedding model selection"],
            )
        )
        self.warnings = [] if overall_ready else ["not ready"]
        self.effective_config = {
            "selected_profile": "oss_high",
            "collection_name": "ci__repo__oss-high__workspace",
        }

    def to_dict(self):
        return {
            "effective_config": self.effective_config,
        }


def test_check_semantic_renders_richer_preflight_state(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(
        "mcp_server.cli.index_management.run_semantic_preflight",
        lambda **kwargs: _FakeReport(overall_ready=False, strict_mode=False),
    )

    result = runner.invoke(index, ["check-semantic"])

    assert result.exit_code == 0
    assert "Can write semantic vectors: ❌" in result.output
    assert "Enrichment: ready - ok" in result.output
    assert "Collection: misconfigured - collection mismatch" in result.output
    assert "Semantic write blocker:" in result.output
    assert "embedding_dimension_mismatch" in result.output


def test_check_semantic_fails_predictably_in_strict_mode(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(
        "mcp_server.cli.index_management.run_semantic_preflight",
        lambda **kwargs: _FakeReport(overall_ready=False, strict_mode=True),
    )

    result = runner.invoke(index, ["check-semantic"])

    assert result.exit_code != 0
    assert "Strict semantic preflight failed" in result.output


# --------------------------------------------------------------------------
# No command may cost the user a working index
# --------------------------------------------------------------------------


def _make_index(directory: Path, name: str, metadata: str | None = None) -> None:
    """Write a real index whose only repository row is ``name``."""
    directory.mkdir(parents=True, exist_ok=True)
    store = SQLiteStore(str(directory / "code_index.db"))
    store.create_repository(f"/{name}", name)
    store.close()
    if metadata is not None:
        (directory / ".index_metadata.json").write_text(metadata)


def _indexed_names(directory: Path) -> list[str]:
    with closing(sqlite3.connect(directory / "code_index.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return [name for (name,) in conn.execute("SELECT name FROM repositories")]


def _indexed_name(directory: Path) -> str:
    (name,) = _indexed_names(directory)
    return name


def _set_journal_mode(directory: Path, mode: str) -> None:
    with closing(sqlite3.connect(directory / "code_index.db")) as conn:
        assert conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0] == mode


def _leave_committed_wal(directory: Path) -> None:
    """Rename the row to ``from-wal``, as a killed process would: only in the WAL."""
    db = directory / "code_index.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL").fetchall()
        conn.execute("UPDATE repositories SET name = 'from-wal'")
        conn.commit()
        crashed = {suffix: Path(f"{db}{suffix}").read_bytes() for suffix in ("", "-wal")}
    for suffix, content in crashed.items():
        Path(f"{db}{suffix}").write_bytes(content)


def _make_index_of_killed_writer(directory: Path) -> None:
    """301 committed rows, most overwritten by a write only ``-journal`` can undo."""
    _make_index(directory, "committed")
    db = directory / "code_index.db"
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        conn.execute("PRAGMA cache_size=5")  # Spill uncommitted pages into the file.
        conn.execute("BEGIN")
        conn.executemany(
            "INSERT INTO repositories (path, name, metadata) VALUES (?, 'committed', ?)",
            [(f"/{number}", "x" * 2000) for number in range(300)],
        )
        conn.execute("COMMIT")
        conn.execute("BEGIN")
        conn.execute("UPDATE repositories SET name = 'uncommitted'")
        crashed = {suffix: Path(f"{db}{suffix}").read_bytes() for suffix in ("", "-journal")}
    assert b"uncommitted" in crashed[""]
    for suffix, content in crashed.items():
        Path(f"{db}{suffix}").write_bytes(content)


def _snapshot(directory: Path) -> dict:
    return {p.name: p.read_bytes() for p in directory.iterdir()}


@pytest.fixture
def workdir(monkeypatch, tmp_path):
    work = tmp_path / "work"
    _make_index(work, "current", metadata='{"git_commit": "current"}')
    monkeypatch.chdir(work)
    return work


@pytest.mark.parametrize(
    "args", [[], ["--force"], ["--sqlite-only"], ["--sample-size", "5"]], ids=str
)
def test_rebuild_refuses_and_leaves_the_index_alone(workdir, args):
    before = _snapshot(workdir)

    result = CliRunner().invoke(index, ["rebuild", *args])

    assert result.exit_code != 0
    assert "mcp-index repository sync --force-full" in result.output
    assert "mcp-index repository register" in result.output
    assert "search can be unavailable until a sync succeeds" in result.output
    assert _snapshot(workdir) == before


def test_status_without_qdrant_key_finishes_the_report(monkeypatch, workdir, capsys):
    for name in ("QDRANT_API_KEY", "QDRANT_REQUIRE_API_KEY", "QDRANT_USE_SERVER", "QDRANT_PATH"):
        monkeypatch.delenv(name, raising=False)

    # Live logging (``log_cli``) resets sys.stdout and so defeats CliRunner here.
    with pytest.raises(SystemExit) as exited:
        index.main(["status"], prog_name="index")
    output = capsys.readouterr().out

    assert exited.value.code == 0, output
    assert "Files indexed: 0" in output
    assert "Vector Index: ⚠️ Not checked" in output
    assert "QDRANT_API_KEY" in output
    assert "Embedding model" in output


def _missing(backup: Path) -> None:
    pass


def _empty(backup: Path) -> None:
    backup.mkdir()


def _metadata_only(backup: Path) -> None:
    backup.mkdir()
    (backup / ".index_metadata.json").write_text("{}")


def _not_a_database(backup: Path) -> None:
    backup.mkdir()
    (backup / "code_index.db").write_text("not a database" * 100)


def _zero_bytes(backup: Path) -> None:
    backup.mkdir()
    (backup / "code_index.db").touch()


def _empty_schema_version(backup: Path) -> None:
    backup.mkdir()
    with closing(sqlite3.connect(backup / "code_index.db")) as conn:
        conn.execute("CREATE TABLE schema_version (version INTEGER)")


def _truncated(backup: Path) -> None:
    _make_index(backup, "backup")
    db = backup / "code_index.db"
    os.truncate(db, db.stat().st_size // 2)


@pytest.mark.parametrize(
    "make_backup",
    [
        _missing,
        _empty,
        _metadata_only,
        _not_a_database,
        _zero_bytes,
        _empty_schema_version,
        _truncated,
    ],
    ids=lambda f: f.__name__.strip("_"),
)
def test_restore_from_an_unusable_backup_keeps_the_current_index(tmp_path, workdir, make_backup):
    backup = tmp_path / "backup"
    make_backup(backup)
    before = _snapshot(workdir)

    result = CliRunner().invoke(index, ["restore", str(backup)])

    assert result.exit_code != 0
    assert "Restore completed" not in result.output
    assert _snapshot(workdir) == before


def test_restore_replaces_index_and_metadata(tmp_path, workdir):
    backup = tmp_path / "backup"
    _make_index(backup, "backup", metadata='{"git_commit": "backup"}')
    before = _snapshot(backup)

    result = CliRunner().invoke(index, ["restore", str(backup)])

    assert result.exit_code == 0, result.output
    assert _indexed_name(workdir) == "backup"
    assert "backup" in (workdir / ".index_metadata.json").read_text()
    assert sorted(_snapshot(workdir)) == [".index_metadata.json", "code_index.db"]
    assert _snapshot(backup) == before
    # A server that kept running does not switch the index back to WAL itself.
    with closing(sqlite3.connect(workdir / "code_index.db")) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_restore_without_backup_metadata_drops_the_replaced_index_metadata(tmp_path, workdir):
    _make_index(tmp_path / "backup", "backup")

    result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code == 0, result.output
    assert _indexed_name(workdir) == "backup"
    assert not (workdir / ".index_metadata.json").exists()


def test_restore_from_the_current_directory_changes_nothing(workdir):
    before = _snapshot(workdir)

    result = CliRunner().invoke(index, ["restore", "."])

    assert result.exit_code != 0
    assert "same file" in result.output
    assert _snapshot(workdir) == before


def test_restore_refuses_while_the_current_index_is_open(tmp_path, workdir):
    _make_index(tmp_path / "backup", "backup")

    with closing(sqlite3.connect(workdir / "code_index.db")) as server:
        server.execute("PRAGMA journal_mode=WAL").fetchall()
        server.execute("SELECT COUNT(*) FROM files").fetchall()
        result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])
        assert server.execute("SELECT name FROM repositories").fetchall() == [("current",)]

    assert result.exit_code != 0
    assert "another process has ./code_index.db open" in result.output
    assert _indexed_name(workdir) == "current"


def test_restore_does_not_replay_a_leftover_wal(tmp_path, workdir):
    """A WAL left by a killed process belongs to the replaced index only."""
    _make_index(tmp_path / "backup", "backup")
    _leave_committed_wal(workdir)

    result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code == 0, result.output
    assert _indexed_name(workdir) == "backup"


def test_restore_replaces_an_unreadable_current_index(tmp_path, workdir):
    _make_index(tmp_path / "backup", "backup")
    (workdir / "code_index.db").write_text("damaged" * 1000)
    (workdir / "code_index.db-wal").write_text("damaged")

    result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code == 0, result.output
    assert _indexed_name(workdir) == "backup"


def test_failed_swap_keeps_the_current_index(monkeypatch, tmp_path, workdir):
    _make_index(tmp_path / "backup", "backup", metadata="{}")

    def _full(*_args, **_kwargs):
        raise OSError("synthetic rename failure")

    monkeypatch.setattr("mcp_server.cli.index_management.os.replace", _full)
    result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code != 0
    assert "synthetic rename failure" in result.output
    assert _indexed_name(workdir) == "current"
    assert "current" in (workdir / ".index_metadata.json").read_text()
    assert sorted(_snapshot(workdir)) == [".index_metadata.json", "code_index.db"]


def test_restore_from_a_private_read_only_backup_stays_private_and_writable(tmp_path, workdir):
    backup = tmp_path / "backup"
    _make_index(backup, "backup", metadata="{}")
    for path in backup.iterdir():
        path.chmod(0o400)

    result = CliRunner().invoke(index, ["restore", str(backup)])

    assert result.exit_code == 0, result.output
    assert _indexed_name(workdir) == "backup"
    for name in ("code_index.db", ".index_metadata.json"):
        mode = stat.S_IMODE((workdir / name).stat().st_mode)
        assert mode & stat.S_IWUSR, name
        if os.name == "posix":
            assert mode == 0o600, name


def test_failed_metadata_step_says_the_index_was_restored(monkeypatch, tmp_path, workdir):
    _make_index(tmp_path / "backup", "backup", metadata='{"git_commit": "backup"}')
    real_replace = os.replace

    def _fail_metadata(source, target):
        if os.path.basename(target) == ".index_metadata.json":
            raise OSError("synthetic metadata failure")
        real_replace(source, target)

    monkeypatch.setattr("mcp_server.cli.index_management.os.replace", _fail_metadata)
    result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code != 0
    assert "The index was restored, but its metadata was not" in result.output
    assert "synthetic metadata failure" in result.output
    assert "Cannot restore" not in result.output
    assert "Restore completed" not in result.output
    assert _indexed_name(workdir) == "backup"
    assert "current" in (workdir / ".index_metadata.json").read_text()


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_restore_refuses_during_an_open_read(tmp_path, workdir, mode):
    _make_index(tmp_path / "backup", "backup")
    _set_journal_mode(workdir, mode)

    with closing(sqlite3.connect(workdir / "code_index.db", isolation_level=None)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT name FROM repositories").fetchall() == [("current",)]
        result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code != 0
    assert "another process has ./code_index.db open" in result.output
    assert _indexed_name(workdir) == "current"


def test_second_restore_refuses_during_an_open_read(tmp_path, workdir):
    for name in ("first", "second"):
        _make_index(tmp_path / name, name)
    result = CliRunner().invoke(index, ["restore", str(tmp_path / "first")])
    assert result.exit_code == 0, result.output

    with closing(sqlite3.connect(workdir / "code_index.db", isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT name FROM repositories").fetchall()
        result = CliRunner().invoke(index, ["restore", str(tmp_path / "second")])

    assert result.exit_code != 0
    assert _indexed_name(workdir) == "first"


@pytest.mark.skipif(os.name == "nt", reason="Windows must release the file before renaming")
def test_restore_locks_out_writers_until_the_index_is_replaced(monkeypatch, tmp_path, workdir):
    _make_index(tmp_path / "backup", "backup")
    real_replace = os.replace
    refused = []

    def _write_first(source, target):
        if os.path.basename(target) == "code_index.db":
            with closing(sqlite3.connect(target, timeout=0)) as writer:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    writer.execute("UPDATE repositories SET name = 'late'")
                refused.append(target)
        real_replace(source, target)

    monkeypatch.setattr("mcp_server.cli.index_management.os.replace", _write_first)
    result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code == 0, result.output
    assert len(refused) == 1
    assert _indexed_name(workdir) == "backup"


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace an open file")
def test_restore_refuses_when_another_process_replaced_the_index(monkeypatch, tmp_path, workdir):
    """The lock would be on the old file, so it would protect nothing."""
    _make_index(tmp_path / "backup", "backup")
    _make_index(tmp_path / "other", "other")
    _set_journal_mode(workdir, "delete")  # In WAL mode SQLite itself notices the move.
    real_connect = sqlite3.connect

    def _replaced_after_open(path, **kwargs):
        conn = real_connect(path, **kwargs)
        if path == "./code_index.db":
            os.replace(tmp_path / "other" / "code_index.db", path)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", _replaced_after_open)
        result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code != 0
    assert "just replaced" in result.output
    assert _indexed_name(workdir) == "other"


def test_restore_rolls_back_a_killed_write_in_the_backup(tmp_path, workdir):
    backup = tmp_path / "backup"
    _make_index_of_killed_writer(backup)
    before = _snapshot(backup)

    result = CliRunner().invoke(index, ["restore", str(backup)])

    assert result.exit_code == 0, result.output
    assert _snapshot(backup) == before
    assert _indexed_names(workdir) == ["committed"] * 301


def test_restore_in_place_after_a_killed_write_loses_nothing(monkeypatch, tmp_path):
    work = tmp_path / "killed"
    _make_index_of_killed_writer(work)
    monkeypatch.chdir(work)

    result = CliRunner().invoke(index, ["restore", "."])

    assert result.exit_code != 0
    assert _indexed_names(work) == ["committed"] * 301


def test_restore_follows_a_symlinked_backup_to_its_wal(tmp_path, workdir):
    _make_index(tmp_path / "real", "stale")
    _leave_committed_wal(tmp_path / "real")
    (tmp_path / "backup").mkdir()
    try:
        (tmp_path / "backup" / "code_index.db").symlink_to(tmp_path / "real" / "code_index.db")
    except OSError:
        pytest.skip("symlinks are not available")

    result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code == 0, result.output
    assert _indexed_name(workdir) == "from-wal"


def test_restore_refuses_a_backup_that_changes_while_it_is_copied(monkeypatch, tmp_path, workdir):
    backup = tmp_path / "backup"
    _make_index(backup, "backup")
    real_copy = shutil.copyfile

    def _copy_then_write(source, target):
        real_copy(source, target)
        Path(f"{source}-wal").write_bytes(b"a server just started writing")

    monkeypatch.setattr("mcp_server.cli.index_management.shutil.copyfile", _copy_then_write)
    before = _snapshot(workdir)
    result = CliRunner().invoke(index, ["restore", str(backup)])

    assert result.exit_code != 0
    assert "changed while it was copied" in result.output
    assert _snapshot(workdir) == before


def test_restore_syncs_the_copy_before_the_rename(monkeypatch, tmp_path, workdir):
    _make_index(tmp_path / "backup", "backup")
    real_replace, real_fsync = os.replace, os.fsync
    events = []
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("sync"), real_fsync(fd)))
    monkeypatch.setattr(os, "replace", lambda *a: (events.append("replace"), real_replace(*a)))

    result = CliRunner().invoke(index, ["restore", str(tmp_path / "backup")])

    assert result.exit_code == 0, result.output
    expected = ["sync", "replace"] if os.name == "nt" else ["sync", "replace", "sync"]
    assert events == expected


def test_backup_rolls_back_a_killed_write(monkeypatch, tmp_path):
    work = tmp_path / "killed"
    _make_index_of_killed_writer(work)
    monkeypatch.chdir(work)
    before = _snapshot(work)

    result = CliRunner().invoke(index, ["backup", str(tmp_path / "backup")])

    assert result.exit_code == 0, result.output
    assert _snapshot(work) == before
    assert _indexed_names(tmp_path / "backup") == ["committed"] * 301


def test_backup_includes_committed_rows_still_in_the_wal(tmp_path, workdir):
    with closing(sqlite3.connect(workdir / "code_index.db")) as server:
        server.execute("PRAGMA journal_mode=WAL").fetchall()
        server.execute("UPDATE repositories SET name = 'from-wal'")
        server.commit()
        result = CliRunner().invoke(index, ["backup", str(tmp_path / "backup")])

    assert result.exit_code == 0, result.output
    assert _indexed_name(tmp_path / "backup") == "from-wal"


def test_failed_backup_keeps_the_earlier_backup(tmp_path, workdir):
    backup = tmp_path / "backup"
    _make_index(backup, "earlier", metadata="{}")
    before = _snapshot(backup)
    (workdir / "code_index.db").write_text("damaged" * 1000)

    result = CliRunner().invoke(index, ["backup", str(backup)])

    assert result.exit_code != 0
    assert "Cannot back up the current index" in result.output
    assert _snapshot(backup) == before


def test_backup_without_an_index_fails(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(index, ["backup", "backup"])

    assert result.exit_code != 0
    assert list(tmp_path.iterdir()) == []


class _NoLocks(sqlite3.Connection):
    """A mount where every file lock fails."""

    def execute(self, sql, *args):
        raise sqlite3.OperationalError("database is locked")


class _NoSharedMemory(sqlite3.Connection):
    """A mount where SQLite cannot map the shared memory that WAL mode needs."""

    def execute(self, sql, *args):
        if sql.replace(" ", "").upper() == "PRAGMAJOURNAL_MODE=WAL":
            raise sqlite3.OperationalError("disk I/O error")
        return super().execute(sql, *args)


@pytest.mark.parametrize("earlier", [False, True], ids=["new-folder", "earlier-backup"])
@pytest.mark.parametrize("fault", [_NoLocks, _NoSharedMemory], ids=["no-locks", "no-shm"])
def test_backup_to_a_mount_where_sqlite_cannot_work(monkeypatch, tmp_path, workdir, fault, earlier):
    backup = tmp_path / "mount" / "backup"
    if earlier:
        _make_index(backup, "earlier", metadata='{"git_commit": "earlier"}')
    real_connect = sqlite3.connect
    mount = os.path.realpath(tmp_path / "mount")

    def _connect(path, **kwargs):
        if os.path.realpath(path).startswith(mount):
            kwargs["factory"] = fault
        return real_connect(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", _connect)
        result = CliRunner().invoke(index, ["backup", str(backup)])

    assert result.exit_code == 0, result.output
    assert sorted(_snapshot(backup)) == [".index_metadata.json", "code_index.db"]
    assert "current" in (backup / ".index_metadata.json").read_text()
    assert _indexed_name(backup) == "current"

    (workdir / "code_index.db").unlink()
    result = CliRunner().invoke(index, ["restore", str(backup)])
    assert result.exit_code == 0, result.output
    assert _indexed_name(workdir) == "current"


@pytest.fixture
def local_temp(monkeypatch, tmp_path):
    folder = tmp_path / "local"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def test_failed_write_keeps_the_earlier_backup(monkeypatch, tmp_path, workdir, local_temp):
    backup = tmp_path / "backup"
    _make_index(backup, "earlier", metadata='{"git_commit": "earlier"}')
    before = _snapshot(backup)
    modes = []

    def _full(reader, writer, *args):
        writer.write(b"half")
        modes.extend(stat.S_IMODE(path.stat().st_mode) for path in local_temp.iterdir())
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copyfileobj", _full)
    result = CliRunner().invoke(index, ["backup", str(backup)])

    assert result.exit_code != 0
    assert "Cannot back up to" in result.output
    assert "No space left on device" in result.output
    assert _snapshot(backup) == before
    assert list(local_temp.iterdir()) == []
    assert len(modes) == 1
    if os.name == "posix":
        assert modes == [0o700]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM handler to run")
def test_terminated_backup_removes_its_temporary_copies(monkeypatch, tmp_path, workdir, local_temp):
    backup = tmp_path / "backup"
    _make_index(backup, "earlier")
    before = _snapshot(backup)
    original = signal.getsignal(signal.SIGTERM)

    def _terminate(*_args):
        assert callable(signal.getsignal(signal.SIGTERM))  # Or this would end pytest.
        assert len(list(local_temp.iterdir())) == 1
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(shutil, "copyfileobj", _terminate)
    result = CliRunner().invoke(index, ["backup", str(backup)])

    assert result.exit_code == 128 + signal.SIGTERM
    assert _snapshot(backup) == before
    assert list(local_temp.iterdir()) == []
    assert signal.getsignal(signal.SIGTERM) == original


def test_backup_needs_room_for_the_temporary_copy(monkeypatch, tmp_path, workdir, local_temp):
    full = [str(local_temp), "."]
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: SimpleNamespace(free=0 if str(path) in full else 1 << 40)
    )

    result = CliRunner().invoke(index, ["backup", str(tmp_path / "backup")])
    assert result.exit_code != 0
    assert "TMPDIR" in result.output

    full.remove(".")  # Only the temporary folder is full: use the index's own.
    result = CliRunner().invoke(index, ["backup", str(tmp_path / "backup")])
    assert result.exit_code == 0, result.output
    assert _indexed_name(tmp_path / "backup") == "current"
    assert sorted(_snapshot(workdir)) == [".index_metadata.json", "code_index.db"]


def test_backup_refuses_a_folder_with_a_leftover_journal(tmp_path, workdir):
    backup = tmp_path / "backup"
    _make_index(backup, "earlier")
    _leave_committed_wal(backup)
    before = _snapshot(backup)

    result = CliRunner().invoke(index, ["backup", str(backup)])

    assert result.exit_code != 0
    assert "Use a new folder" in result.output
    assert _snapshot(backup) == before
