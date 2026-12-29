"""A registered repository can pull an archive that another clone of it published.

The registration ID is a hash of the clone's own path, so it differs between
machines. The archive also names its GitHub repository. These tests publish with
the real exporter and pull with the real command.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import mcp_server.artifacts.artifact_download as artifact_download
from mcp_server.artifacts.artifact_download import (
    ArtifactIdentityMismatch,
    IndexArtifactDownloader,
)
from mcp_server.artifacts.artifact_upload import IndexArtifactUploader
from mcp_server.artifacts.multi_repo_artifact_coordinator import MultiRepoArtifactCoordinator
from mcp_server.artifacts.publisher import ArtifactPublisher
from mcp_server.cli.artifact_commands import artifact as artifact_cli
from mcp_server.cli.repository_commands import repository as repository_cli
from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git, git_head
from tests.test_startup_index_download import github  # noqa: F401
from tests.test_v13_data_storage import _build_semantic_fixture, runtime  # noqa: F401

ORIGIN = "https://github.com/Owner/Repo.git"
SEED = {"hello.py": "def unusual_greeting():\n    return 1\n", "b.py": "def b():\n    pass\n"}


def _invoke(command, args):
    """Run a command. Without this, pytest's live logging resets stdout and loses the output."""
    before = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        return CliRunner().invoke(command, args)
    finally:
        logging.disable(before)


@pytest.fixture
def world(tmp_path, monkeypatch, github):  # noqa: F811
    """A publisher's clone with an index, and a registered clone at another path."""
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(tmp_path / "server" / "registry.json"))
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    publisher, publisher_id = build_temp_repo(tmp_path, "publisher", seed_files=SEED)
    git(publisher, "remote", "add", "origin", ORIGIN)
    with boot_test_server(tmp_path / "server", [publisher]) as server:
        result = server.repo_resolver._index_manager.rebuild_repository_index(publisher_id)
        assert result.action == "full_index", result
        server.store_registry.shutdown()
        index = Path(server.registry.get(publisher_id).index_path)

    receiver = tmp_path / "elsewhere" / "receiver"
    receiver.parent.mkdir()
    git(tmp_path, "clone", "-q", str(publisher), str(receiver))
    git(receiver, "remote", "set-url", "origin", ORIGIN)
    git(receiver, "remote", "set-head", "origin", "main")
    registry = RepositoryRegistry()
    receiver_id = registry.register_repository(str(receiver))
    assert receiver_id != publisher_id

    def export(change=None, *, drop=None, name="first"):
        """Export the publisher's index and offer it, signed after ``change``."""
        uploader = IndexArtifactUploader(repo_path=publisher)
        index = RepositoryRegistry().get(publisher_id).index_path
        archive, checksum, size = uploader.compress_indexes(
            github.root / f"mcp-index-{name}.tar.gz", repo_path=publisher, index_path=index
        )
        metadata = uploader.create_metadata(
            checksum,
            size,
            repo_id=publisher_id,
            tracked_branch="main",
            commit=git_head(publisher),
            index_path=index,
        )
        metadata.update(change or {})
        for key in drop or ():
            metadata.pop(key, None)
        github.offer(publisher, archive, json.dumps(metadata))
        return metadata

    def advance() -> str:
        """The publisher commits and indexes; the other clone runs ``git pull``."""
        (publisher / "later.py").write_text("def added_later():\n    return 2\n")
        git(publisher, "add", "later.py")
        git(publisher, "commit", "-qm", "later")
        result = _invoke(repository_cli, ["sync", "--repo-id", publisher_id])
        assert result.exit_code == 0, result.output
        git(receiver, "pull", "-q", str(publisher), "main")
        assert git_head(receiver) == git_head(publisher)
        return git_head(publisher)

    def pull(*options):
        return _invoke(artifact_cli, ["pull", "--latest", "--repository", receiver_id, *options])

    def installed() -> Path | None:
        row = RepositoryRegistry().get(receiver_id)
        path = Path(row.index_path)
        return path if row.index_generation and path.is_file() else None

    return SimpleNamespace(
        publisher=publisher,
        publisher_id=publisher_id,
        receiver=receiver,
        receiver_id=receiver_id,
        index=index,
        export=export,
        advance=advance,
        pull=pull,
        installed=installed,
        github=github,
    )


def _dump(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        return "\n".join(conn.iterdump())


def _chunks(path: Path) -> list:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT f.relative_path, c.chunk_id, c.content FROM code_chunks c "
            "JOIN files f ON f.id = c.file_id WHERE c.chunk_id NOT LIKE 'history:%' ORDER BY 1, 2"
        ).fetchall()


def test_an_archive_from_another_clone_is_installed(world):
    metadata = world.export()
    assert metadata["repo_id"] == world.publisher_id
    assert metadata["source_repository"] == "owner/repo"

    result = world.pull()

    assert result.exit_code == 0, result.output
    installed = world.installed()
    assert installed is not None
    assert _chunks(installed) == _chunks(world.index) != []
    # Nothing in the installed index still names the publisher's clone.
    dump = _dump(installed)
    assert world.publisher_id not in dump
    assert str(world.publisher) not in dump
    assert str(world.receiver / "hello.py") in dump


@pytest.mark.parametrize(
    "command",
    [
        ["sync", "--repository", "receiver"],
        ["recover", "--branch", "main", "--repository", "receiver"],
    ],
)
def test_the_other_restore_commands_accept_it_too(world, command):
    world.export()
    result = _invoke(artifact_cli, command)
    assert world.installed() is not None, result.output


def test_push_and_pull_commands_share_an_index(world):
    metadata_path = world.github.root / "artifact-metadata.json"
    pushed = _invoke(
        artifact_cli,
        ["push", "--repository", world.publisher_id, "--prepare-only"]
        + ["--metadata-output", str(metadata_path)],
    )
    assert pushed.exit_code == 0, pushed.output
    archive = Path(json.loads(pushed.output.splitlines()[-1])["archive"])
    named = archive.rename(archive.with_name("mcp-index-pushed.tar.gz"))
    world.github.offer(world.publisher, named, metadata_path.read_text())
    result = world.pull()
    assert result.exit_code == 0, result.output
    assert world.installed() is not None


@pytest.mark.parametrize("path", ["publish-workspace", "on-reindex"])
def test_every_way_to_publish_names_the_repository(world, monkeypatch, tmp_path, path):
    monkeypatch.setenv("MCP_ATTESTATION_MODE", "skip")
    monkeypatch.chdir(tmp_path)  # A server does not run in the repository it publishes.
    sent = []
    monkeypatch.setattr(
        IndexArtifactUploader,
        "upload_direct",
        lambda self, archive, metadata, **kwargs: sent.append(metadata),
    )
    if path == "publish-workspace":
        (result,) = MultiRepoArtifactCoordinator().publish_workspace([world.publisher_id])
        assert result.success, result.error
    else:
        publisher = ArtifactPublisher(IndexArtifactUploader(repo="owner/repo"))
        monkeypatch.setattr(publisher, "_move_latest_pointer", lambda *a, **k: None)
        monkeypatch.setattr(publisher, "_check_is_latest", lambda *a, **k: True)
        publisher.publish_on_reindex(
            world.publisher_id,
            git_head(world.publisher),
            index_path=world.index,
            repo_path=world.publisher,
        )
    assert [metadata["source_repository"] for metadata in sent] == ["owner/repo"]


def test_vectors_from_another_clone_are_installed(
    runtime, github, monkeypatch, tmp_path  # noqa: F811
):
    publisher, registry, publisher_id, _store, manager = runtime
    git(publisher, "remote", "add", "origin", ORIGIN)
    ctx, settings = _build_semantic_fixture(runtime, monkeypatch)
    # A real configuration does not carry a fingerprint; it is computed.
    profiles = json.loads(settings.semantic_profiles_json)
    del profiles["fixture"]["compatibility_fingerprint"]
    local = settings.model_copy(update={"semantic_profiles_json": json.dumps(profiles)})
    monkeypatch.setattr(artifact_download, "get_settings", lambda: local)
    branch = registry.get(publisher_id).tracked_branch
    uploader = IndexArtifactUploader(repo_path=publisher)
    index = Path(ctx.sqlite_store.db_path)
    with manager.dispatcher._semantic_registry.lease(publisher_id) as indexer:
        archive, checksum, size = uploader.compress_indexes(
            github.root / "mcp-index-vectors.tar.gz",
            repo_path=publisher,
            index_path=index,
            semantic_indexer=indexer,
        )
    metadata = uploader.create_metadata(
        checksum,
        size,
        repo_id=publisher_id,
        tracked_branch=branch,
        commit=git_head(publisher),
        index_path=index,
    )
    github.offer(publisher, archive, json.dumps(metadata))

    receiver = tmp_path / "elsewhere" / "receiver"
    receiver.parent.mkdir()
    git(tmp_path, "clone", "-q", str(publisher), str(receiver))
    git(receiver, "remote", "set-url", "origin", ORIGIN)
    receiver_id = registry.register_repository(str(receiver))
    row = registry.get(receiver_id)
    result = IndexArtifactDownloader(repo_path=receiver, index_manager=manager).download_latest(
        output_dir=tmp_path / "download",
        repo_id=receiver_id,
        repo_path=receiver,
        tracked_branch=branch,
        target_commit=row.current_commit,
    )

    installed = Path(registry.get(receiver_id).index_path)
    assert result.installed_items == [str(installed)]
    with manager.dispatcher._semantic_registry.lease(receiver_id) as indexer:
        points, _ = indexer.qdrant.scroll(indexer.collection, with_payload=True, limit=100)
    payloads = json.dumps([p.payload for p in points if p.id != indexer.PROVENANCE_POINT_ID])
    assert str(receiver / "hello.py") in payloads
    for text in (payloads, _dump(installed)):
        assert publisher_id not in text
        assert f"{publisher}/" not in text


def test_fetch_workspace_accepts_it(world):
    world.export()
    coordinator = MultiRepoArtifactCoordinator()
    (result,) = coordinator.fetch_workspace([world.receiver_id])
    assert result.success, result.error
    assert world.installed() is not None


@pytest.mark.parametrize(
    "named",
    ["someone/repo", "owner/other", "owner/repo-fork", "", ["owner/repo"], 1],
)
def test_an_archive_of_another_repository_is_refused(world, named):
    """Whatever registration ID it carries."""
    world.export({"source_repository": named, "repo_id": world.receiver_id}, drop=["manifest_v2"])
    assert world.pull().exit_code != 0
    world.export({"source_repository": named}, name="second")
    assert world.pull().exit_code != 0
    assert world.installed() is None


def test_an_older_archive_from_another_clone_is_refused(world):
    world.export(drop=["source_repository"])
    result = world.pull()
    assert result.exit_code != 0
    assert "publish it again" in result.output
    assert world.installed() is None


def test_an_older_archive_from_this_clone_is_still_accepted(world):
    world.export({"repo_id": world.receiver_id}, drop=["source_repository", "manifest_v2"])
    result = world.pull()
    assert result.exit_code == 0, result.output
    assert world.installed() is not None


@pytest.mark.parametrize(
    "change,message",
    [
        ({"tracked_branch": "other", "branch": "other"}, "matched the requested identity"),
        ({"commit": "0" * 40}, "matched the requested identity"),
        ({"timestamp": "2020-01-01T00:00:00Z"}, "freshness"),
        ({"checksum": "0" * 64}, "integrity"),
        ({"artifact_type": "delta", "base_commit": "a", "target_commit": "b"}, "Delta"),
    ],
)
def test_the_other_checks_still_apply(world, change, message):
    world.export(change, drop=["manifest_v2"])
    result = world.pull()
    assert result.exit_code != 0
    assert message in result.output
    assert world.installed() is None


def test_an_unsigned_archive_is_refused(world):
    metadata = world.export()
    archive = world.github.root / "mcp-index-first.tar.gz"
    world.github.offer(world.publisher, archive, json.dumps(metadata), signed=False)
    result = world.pull()
    assert result.exit_code != 0
    assert "ATTESTATION_PREREQ" in result.output
    assert world.installed() is None


def test_another_embedding_model_is_refused(world, monkeypatch):
    world.export(
        {"compatibility": {"schema_version": "7", "embedding_model": "another"}},
        drop=["manifest_v2"],
    )
    result = world.pull()
    assert result.exit_code != 0
    assert "Embedding model mismatch" in result.output
    assert world.installed() is None


def test_an_origin_that_changed_during_the_download_is_refused(world, monkeypatch):
    world.export()
    original = IndexArtifactDownloader._restore_downloaded_payload

    def restore(self, *args, **kwargs):
        extracted = original(self, *args, **kwargs)
        git(world.receiver, "remote", "set-url", "origin", "https://github.com/owner/fork.git")
        return extracted

    monkeypatch.setattr(IndexArtifactDownloader, "_restore_downloaded_payload", restore)
    assert world.pull().exit_code != 0
    assert world.installed() is None


# ---------------------------------------------------------------------------
# The checkout moved after registration or after the last sync
# ---------------------------------------------------------------------------

RECEIVER = ["--repository", "receiver"]
PULL = ["pull", "--latest", *RECEIVER]
RECOVER = ["recover", "--branch", "main", *RECEIVER]
SYNC = ["sync", *RECEIVER]
FETCH = ["fetch-workspace"]


def _run(world, command):
    if command == FETCH:
        command = [*FETCH, "--repository", world.receiver_id]
    return _invoke(artifact_cli, command)


def _downloaded(world) -> bool:
    calls = world.github.calls
    downloaded = calls.exists() and "/zip" in calls.read_text()
    calls.unlink(missing_ok=True)
    return downloaded


def _state(world):
    """Which index is in service, and whether it can be used."""
    row = RepositoryRegistry().get(world.receiver_id)
    digest = None
    if world.installed():
        digest = hashlib.sha256(world.installed().read_bytes()).hexdigest()
    # Informational: the last commit and branch that were seen, and the last error.
    seen = {"current_commit": None, "current_branch": None, "last_sync_error": None}
    return {**asdict(row), **seen}, digest, ReadinessClassifier.classify_registered(row).state.value


@pytest.mark.parametrize("command", [PULL, RECOVER, SYNC, FETCH], ids=lambda c: c[0])
@pytest.mark.parametrize("indexed", [False, True], ids=["no-index", "older-index"])
def test_restore_uses_the_commit_that_is_checked_out(world, several, command, indexed):
    world.export()
    several.keep(1, "mcp-index-older-main")
    if indexed:
        assert world.pull().exit_code == 0
    commit = world.advance()
    world.export(name="second")
    several.keep(2, "mcp-index-newer-main")
    several.downloads()

    result = _run(world, command)

    assert result.exit_code == 0, result.output
    row = RepositoryRegistry().get(world.receiver_id)
    assert row.last_indexed_commit == commit
    assert _state(world)[2] == "ready"
    assert any(path == "later.py" for path, *_ in _chunks(world.installed()))
    # `sync` updates an index that exists without downloading.
    assert several.downloads() == ([] if command == SYNC and indexed else ["2"])


def test_an_explicit_commit_still_decides(world, several):
    older = git_head(world.receiver)
    world.export()
    several.keep(1, f"mcp-index-{older}")
    assert world.pull().exit_code == 0
    newer = world.advance()
    world.export(name="second")
    several.keep(2, f"mcp-index-{newer}")
    before = _state(world)
    several.downloads()

    result = _run(world, ["recover", "--commit", older, *RECEIVER])
    assert result.exit_code != 0
    assert "commit mismatch" in result.output
    assert several.downloads() == ["1"]  # Not the other archive instead.
    assert _state(world) == before

    result = _run(world, ["recover", "--commit", newer, *RECEIVER])
    assert result.exit_code == 0, result.output
    assert several.downloads() == ["2"]
    assert RepositoryRegistry().get(world.receiver_id).last_indexed_commit == newer


@pytest.mark.parametrize("command", [PULL, RECOVER, SYNC, FETCH], ids=lambda c: c[0])
@pytest.mark.parametrize("checkout", [["-qb", "feature"], ["-q", "--detach"]], ids=["b", "d"])
def test_nothing_is_restored_outside_the_tracked_branch(world, command, checkout):
    """Even if HEAD is the commit of the archive of the tracked branch."""
    commit = world.advance()
    world.export()
    git(world.receiver, "checkout", *checkout)
    assert git_head(world.receiver) == commit
    before = _state(world)
    _downloaded(world)

    result = _run(world, command)

    assert "✅ Local index" not in result.output
    if command != FETCH:
        assert result.exit_code != 0
    assert not _downloaded(world)
    assert _state(world) == before


@pytest.mark.parametrize("command", [PULL, RECOVER, SYNC, FETCH], ids=lambda c: c[0])
def test_nothing_is_restored_when_git_does_not_name_the_commit(world, monkeypatch, command):
    world.export()
    original = ReadinessClassifier.classify_registered.__func__

    def unknown(cls, repo_info, *args, **kwargs):
        readiness = original(cls, repo_info, *args, **kwargs)
        return replace(readiness, current_commit=None)

    monkeypatch.setattr(ReadinessClassifier, "classify_registered", classmethod(unknown))
    result = _run(world, command)
    assert result.exit_code != 0
    assert "Git did not say which commit" in result.output
    assert not _downloaded(world)
    assert world.installed() is None


@pytest.mark.parametrize("command", [PULL, RECOVER, FETCH], ids=lambda c: c[0])
def test_a_failed_restore_leaves_the_index_in_service(world, command):
    world.export()
    assert world.pull().exit_code == 0
    stale = world.export(name="stale")  # The older content, below signed as the new commit's.
    commit = world.advance()
    stale["commit"] = commit
    del stale["manifest_v2"]
    archive = world.github.root / "mcp-index-stale.tar.gz"
    world.github.offer(world.publisher, archive, json.dumps(stale))
    before = _state(world)
    assert before[2] == "stale_commit"
    _downloaded(world)

    result = _run(world, command)

    assert "✅ Local index" not in result.output
    assert _downloaded(world)
    assert _state(world) == before
    world.export(name="second")
    assert _run(world, command).exit_code == 0
    assert _state(world)[2] == "ready"


@pytest.mark.parametrize("later", [False, True], ids=["same-commit", "later-commit"])
@pytest.mark.parametrize("command", [PULL, FETCH], ids=lambda c: c[0])
def test_ctrl_c_during_a_restore_leaves_the_index_in_service(world, monkeypatch, command, later):
    world.export()
    assert world.pull().exit_code == 0
    if later:
        world.advance()
        world.export(name="second")
    before = _state(world)
    reached = []

    def interrupt(*_args):
        reached.append(True)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "import_artifact_rows", interrupt)
        assert _run(world, command).exit_code != 0
    assert reached == [True]
    assert _state(world) == before
    assert before[2] == ("stale_commit" if later else "ready")
    assert _run(world, command).exit_code == 0
    assert _state(world)[2] == "ready"


@pytest.mark.parametrize("later", [False, True], ids=["same-commit", "later-commit"])
def test_a_process_killed_during_a_restore_leaves_the_index_in_service(world, later):
    world.export()
    assert world.pull().exit_code == 0
    if later:
        world.advance()
        world.export(name="second")
    row, digest, state = _state(world)
    pid = os.fork()
    if pid == 0:
        try:
            SQLiteStore.import_artifact_rows = lambda *_args: os._exit(41)
            _run(world, PULL)
        finally:
            os._exit(42)
    # A child that hangs is ended, so this test cannot block the run.
    deadline = time.monotonic() + 120
    ended, status = os.waitpid(pid, os.WNOHANG)
    while not ended and time.monotonic() < deadline:
        time.sleep(0.05)
        ended, status = os.waitpid(pid, os.WNOHANG)
    if not ended:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        pytest.fail("The child process did not reach the restore in 120 seconds")
    assert os.waitstatus_to_exitcode(status) == 41

    after, after_digest, after_state = _state(world)
    assert after["staleness_reason"] == "index_publication_pending"
    assert (after["index_generation"], after_digest) == (row["index_generation"], digest)
    assert after_state == state == ("stale_commit" if later else "ready")

    result = _invoke(repository_cli, ["sync", "--repo-id", world.receiver_id])
    assert result.exit_code == 0, result.output
    row = RepositoryRegistry().get(world.receiver_id)
    assert row.staleness_reason is None
    assert (row.index_generation != after["index_generation"]) is later
    assert _state(world)[2] == "ready"


# ---------------------------------------------------------------------------
# What the publisher writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/Owner/Repo",
        "https://github.com/owner/repo.git/",
        "https://user:hunter2@github.com/owner/repo.git",
        "https://ghp_hunter2@GitHub.com/OWNER/repo.git",
        "git@github.com:owner/Repo.git",
        "ssh://git@github.com/owner/repo.git",
        "ssh://git@github.com:22/owner/repo",
    ],
)
def test_every_form_of_one_origin_gives_one_name(world, origin, caplog, capsys):
    git(world.publisher, "remote", "set-url", "origin", origin)
    metadata = world.export()
    assert metadata["source_repository"] == "owner/repo"
    captured = capsys.readouterr()
    assert "hunter2" not in json.dumps(metadata) + caplog.text + captured.out + captured.err


@pytest.mark.parametrize(
    "origin", [None, "https://gitlab.com/owner/repo.git", "https://github.com/me/fork.git"]
)
def test_no_name_is_written_for_a_checkout_of_something_else(world, origin):
    """``--repo`` can publish from a checkout whose origin is not that repository."""
    git(world.publisher, "remote", "remove", "origin")
    if origin:
        git(world.publisher, "remote", "add", "origin", origin)
    uploader = IndexArtifactUploader(repo="owner/repo", repo_path=world.publisher)
    metadata = uploader.create_metadata(
        "a" * 64, 1, tracked_branch="main", commit="b" * 40, index_path=world.index
    )
    assert "source_repository" not in metadata


def test_prepared_upload_keeps_the_exact_identity(world):
    """Uploading prepared bytes is for the clone that prepared them."""
    metadata = world.export()
    downloader = IndexArtifactDownloader(repo="owner/repo")
    same = dict(tracked_branch="main", target_commit=metadata["commit"])
    assert not downloader.validate_artifact_identity(
        metadata, repo_id=world.receiver_id, any_clone=True, **same
    )
    reasons = downloader.validate_artifact_identity(metadata, repo_id=world.receiver_id, **same)
    assert any("repo_id mismatch" in reason for reason in reasons)


# ---------------------------------------------------------------------------
# Several candidates
# ---------------------------------------------------------------------------


def _candidates(world, monkeypatch, outcomes):
    """Pull with ``outcomes`` (name -> exception or None), newest first."""
    downloader = IndexArtifactDownloader(repo_path=world.receiver)
    tried = []

    def select(candidate, **_kwargs):
        tried.append(candidate["name"])
        if outcomes[candidate["name"]] is not None:
            raise outcomes[candidate["name"]]
        return candidate["name"]

    monkeypatch.setattr(downloader, "list_artifacts", lambda: [{"name": n} for n in outcomes])
    monkeypatch.setattr(downloader, "download_selected_artifact", select)
    try:
        result = downloader.download_latest(
            output_dir=world.receiver.parent, repo_id=world.receiver_id
        )
    except ValueError as exc:
        result = exc
    return result, tried


# Stands in for ``gh`` when it offers several artifacts, each with its own bytes.
SEVERAL = """\
#!{python}
import pathlib, sys
root = pathlib.Path({root!r})
path = next((arg for arg in sys.argv if arg.startswith("/repos/")), "")
if path.endswith("/actions/artifacts"):
    print((root / "items").read_text())
elif path.endswith("/zip"):
    number = path.split("/")[-2]
    with (root / "downloads").open("a") as log:
        log.write(number + "\\n")
    sys.stdout.buffer.write((root / (number + ".zip")).read_bytes())
else:
    sys.argv[0] = str(root / "bin" / "gh")
    exec(compile(pathlib.Path(sys.argv[0]).read_text(), "gh", "exec"))
"""


@pytest.fixture
def several(world, monkeypatch, tmp_path):
    """Keep each exported archive under its own number; the last ones are the newest."""
    root, items = world.github.root, []
    bindir = tmp_path / "several"
    bindir.mkdir()
    (bindir / "gh").write_text(SEVERAL.format(python=sys.executable, root=str(root)))
    (bindir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    def keep(number, name, commit=None, newest=True):
        shutil.copyfile(root / "artifact.zip", root / f"{number}.zip")
        item = json.loads((root / "item.json").read_text())
        created = f"202{6 if newest else 5}-01-01T00:00:{len(items):02}Z"
        items.append({**item, "id": number, "name": name, "created_at": created})
        if commit:
            items[-1]["workflow_run"] = {"head_sha": commit}
        (root / "items").write_text("\n".join(map(json.dumps, items)))

    def downloads():
        log = root / "downloads"
        numbers = log.read_text().split() if log.exists() else []
        log.unlink(missing_ok=True)
        return numbers

    return SimpleNamespace(keep=keep, downloads=downloads)


@pytest.mark.parametrize("fault", ["expired", "unsigned"])
@pytest.mark.parametrize("prefix", ["mcp-index", "index"])
def test_this_clones_own_unusable_archive_does_not_hide_a_newer_one(world, several, prefix, fault):
    """``push`` names archives ``mcp-index-*``; automatic publication uses ``index-*``."""
    old = {"timestamp": "2020-01-01T00:00:00+00:00"} if fault == "expired" else {}
    own = world.export({"repo_id": world.receiver_id, **old}, drop=["manifest_v2"])
    if fault == "unsigned":
        archive = world.github.root / "mcp-index-first.tar.gz"
        world.github.offer(world.publisher, archive, json.dumps(own), signed=False)
    several.keep(1, f"mcp-index-{world.receiver_id}-main")
    refused = world.pull()
    assert refused.exit_code != 0  # Alone, it is not usable.
    assert {"expired": "stale_age", "unsigned": "ATTESTATION"}[fault] in refused.output
    assert several.downloads() == ["1"]

    world.export(name="second")
    several.keep(2, f"{prefix}-{world.publisher_id}-main")
    # More archives of other commits than the search tries, all newer.
    for number in range(100, 100 + 2 * artifact_download.MAX_IDENTITY_CANDIDATES):
        several.keep(number, f"index-{number}", commit="0" * 40)

    result = world.pull()

    assert result.exit_code == 0, result.output
    assert world.installed() is not None
    assert several.downloads() == ["2"]


@pytest.mark.parametrize("fault", ["unsigned", "expired", "damaged", "content", "gone"])
@pytest.mark.parametrize(
    "command", [PULL, RECOVER, ["recover", "--commit", "HEAD", *RECEIVER]], ids=["p", "b", "c"]
)
def test_an_unusable_newest_archive_does_not_hide_an_older_one(world, several, command, fault):
    change = {"timestamp": "2020-01-01T00:00:00+00:00"} if fault == "expired" else {}
    newest = world.export(change, name="newest")
    commit = world.advance() if fault == "content" else git_head(world.receiver)
    command = [commit if part == "HEAD" else part for part in command]
    archive = world.github.root / "mcp-index-newest.tar.gz"
    if fault == "unsigned":
        world.github.offer(world.publisher, archive, json.dumps(newest), signed=False)
    elif fault == "content":  # Signed as this commit's, but it lacks one of its files.
        newest["commit"] = commit
        del newest["manifest_v2"]
        world.github.offer(world.publisher, archive, json.dumps(newest))
    several.keep(2, f"mcp-index-{commit}-main-2", commit=commit)
    world.export()
    several.keep(1, f"mcp-index-{commit}-main", newest=False)
    if fault == "damaged":
        (world.github.root / "2.zip").write_bytes(b"not a zip")
    elif fault == "gone":
        (world.github.root / "2.zip").unlink()

    result = _run(world, command)

    assert result.exit_code == 0, result.output
    assert several.downloads() == ["2", "1"]
    assert _state(world)[2] == "ready"
    (line,) = [text for text in result.output.splitlines() if "was not used" in text]
    assert f"mcp-index-{commit}-main-2 was not used" in line
    reasons = {
        "unsigned": "ATTESTATION_PREREQ",
        "expired": "stale_age",
        "damaged": "BadZipFile",
        "content": "lacks 1 committed file",
        "gone": "the download failed",
    }
    assert reasons[fault] in line


@pytest.mark.parametrize("command", [PULL, RECOVER], ids=["pull", "recover"])
def test_no_signature_is_waived_when_every_archive_is_unsigned(world, several, command):
    for number in (1, 2):
        metadata = world.export(name=str(number))
        archive = world.github.root / f"mcp-index-{number}.tar.gz"
        world.github.offer(world.publisher, archive, json.dumps(metadata), signed=False)
        several.keep(number, f"mcp-index-main-{number}")
    result = _run(world, command)
    assert result.exit_code != 0
    assert several.downloads() == ["2", "1"]
    assert "Error: ATTESTATION_PREREQ" in result.output
    assert world.installed() is None


def test_the_search_stops_after_a_newer_index_was_published(world, monkeypatch):
    newer = artifact_download.ArtifactSuperseded("superseded")
    result, tried = _candidates(world, monkeypatch, {"mcp-index-x": newer, "mcp-index-y": None})
    assert result is newer
    assert tried == ["mcp-index-x"]


def test_the_search_ends_at_its_time_limit(world, monkeypatch):
    monkeypatch.setattr(artifact_download, "CANDIDATE_SEARCH_SECONDS", -1)
    result, tried = _candidates(world, monkeypatch, {"mcp-index-x": None})
    assert isinstance(result, ArtifactIdentityMismatch) and tried == []


def test_an_archive_with_embeddings_does_not_hide_a_text_only_one(world, several):
    world.export()
    several.keep(1, "mcp-index-text")
    compatibility = {
        "schema_version": "7",
        "embedding_model": "any",
        "semantic_profiles": {"any": {"compatibility_fingerprint": "f"}},
    }
    world.export({"compatibility": compatibility}, drop=["manifest_v2"], name="embeddings")
    several.keep(2, "mcp-index-embeddings")
    refused = _invoke(artifact_cli, ["pull", "--artifact-id", "2", *RECEIVER])
    assert refused.exit_code != 0
    assert "semantic search is off here" in refused.output
    several.downloads()

    result = world.pull()

    assert result.exit_code == 0, result.output
    assert world.installed() is not None
    assert several.downloads() == ["2", "1"]


@pytest.mark.parametrize(
    "run,listed",
    [
        ({"repository_id": 1, "head_repository_id": 1}, True),
        ({"repository_id": 1, "head_repository_id": 2}, False),
        ({"repository_id": 1, "head_repository_id": None}, False),
        ({"repository_id": 1}, False),
        (None, False),
        ({"head_sha": "a" * 40}, True),
    ],
)
def test_archives_from_workflow_runs_of_forks_are_not_listed(monkeypatch, run, listed):
    def fetch(command, output, _limit, _deadline):
        if "actions/artifacts" in command[2]:
            item = {"id": 1, "name": "mcp-index-a", "created_at": "2026-01-01", "workflow_run": run}
            output.write((json.dumps(item) + "\n").encode())

    monkeypatch.setattr(artifact_download, "_download_bounded", fetch)
    assert len(IndexArtifactDownloader(repo="owner/repo").list_artifacts()) == listed


def test_an_incompatible_archive_does_not_hide_the_next_one(world, monkeypatch):
    from mcp_server.artifacts.artifact_download import ArtifactIncompatible

    wrong = ArtifactIncompatible("Embedding model mismatch")
    result, _ = _candidates(world, monkeypatch, {"mcp-index-x": wrong, "mcp-index-y": None})
    assert result == "mcp-index-y"
    # Nothing fits: the useful reason is reported.
    result, _ = _candidates(
        world, monkeypatch, {"mcp-index-x": wrong, "mcp-index-y": ArtifactIdentityMismatch("no")}
    )
    assert result is wrong


def test_two_registered_clones_keep_their_own_index(world):
    """Pulling into one clone does not touch the other clone's generation."""
    registry, other = RepositoryRegistry(), world.publisher_id
    before = hashlib.sha256(world.index.read_bytes()).hexdigest()
    row = registry.get(other)
    world.export()
    assert world.pull().exit_code == 0
    after = RepositoryRegistry().get(other)
    assert hashlib.sha256(world.index.read_bytes()).hexdigest() == before
    assert (after.index_path, after.index_generation) == (row.index_path, row.index_generation)
    assert world.installed().is_relative_to(world.receiver)
