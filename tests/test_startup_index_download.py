"""A startup index download is verified and never replaces an existing index.

``IndexDiscovery`` emptied ``.mcp-index`` before it copied the downloaded files,
without the writer lock, so it could remove ``writer.lock`` and the published
generation of a registered repository. It also installed any artifact with a
matching name. It now uses the same verified path as ``mcp-index artifact``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import mcp_server.artifacts.artifact_download as artifact_download
import mcp_server.gateway as gateway
from mcp_server.artifacts.artifact_download import IndexArtifactDownloader
from mcp_server.artifacts.artifact_upload import IndexArtifactUploader
from mcp_server.config import settings as settings_module
from mcp_server.config.settings import get_settings
from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.indexing import lock_registry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.index_discovery import IndexDiscovery
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git, git_head

WAIT = 30
SCHEMA = str(SQLiteStore.SCHEMA_VERSION)
FILES = {"a.py": "def a():\n    pass\n", ".mcp-index.json": '{"enabled": true}\n'}

# Stands in for the GitHub CLI. A signature is valid when the bundle holds the
# digest of the signed file.
FAKE_GH = """\
#!{python}
import hashlib, json, pathlib, shutil, sys, time
root = pathlib.Path({root!r})
args = sys.argv[1:]
with (root / "calls").open("a") as log:
    log.write(" ".join(args) + "\\n")
if (root / "logged-out").exists() and args != ["--version"]:
    sys.exit(4)
if (root / "hang").exists() and (root / "hang").read_text() in " ".join(args):
    time.sleep(20)
if args[:2] == ["repo", "view"]:
    print("owner/repo")
elif args[:2] == ["attestation", "verify"]:
    bundle = pathlib.Path(args[args.index("--bundle") + 1]).read_text()
    digest = hashlib.sha256(pathlib.Path(args[2]).read_bytes()).hexdigest()
    sys.exit(0 if bundle == digest else 1)
elif args[:1] == ["api"]:
    path = next(arg for arg in args if arg.startswith("/repos/"))
    if path.endswith("/zip"):
        if "--output" in args:
            shutil.copyfile(root / "artifact.zip", args[args.index("--output") + 1])
        else:
            sys.stdout.buffer.write((root / "artifact.zip").read_bytes())
    elif path.endswith("/actions/artifacts"):
        item = json.loads((root / "item.json").read_text())
        if "--jq" in args:
            print(json.dumps(item))
        else:
            print("HTTP/2 200 OK\\n\\n" + json.dumps({{"artifacts": [item]}}))
"""


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def _database(path: Path, marker: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    SQLiteStore(str(path)).close()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE marker (value TEXT)")
        conn.execute("INSERT INTO marker VALUES (?)", (marker,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return path


def _marker(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT value FROM marker").fetchone()[0]


@pytest.fixture
def github(tmp_path, monkeypatch):
    """Offer one artifact through a stand-in ``gh``; ``publish`` replaces it."""
    root = tmp_path / "github"
    (root / "bin").mkdir(parents=True)
    script = root / "bin" / "gh"
    script.write_text(FAKE_GH.format(python=sys.executable, root=str(root)))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("MCP_INDEX_PATHS", ".mcp-index")
    for name in ("MODE", "SOURCE_REF", "SIGNER_DIGEST"):
        monkeypatch.delenv(f"MCP_ATTESTATION_{name}", raising=False)
    database = _database(root / "code_index.db", "downloaded")

    def publish(repo: Path, *, signed=True, branch="main", checksum=None, model=None) -> None:
        model = model or get_settings().semantic_embedding_model
        index_metadata = root / ".index_metadata.json"
        index_metadata.write_text(json.dumps({"embedding_model": model}))
        archive = root / "mcp-index-archive.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(database, arcname=database.name)
            tar.add(index_metadata, arcname=index_metadata.name)
        metadata = json.dumps(
            {
                "repo_id": "owner/repo",
                "branch": branch,
                "tracked_branch": branch,
                "commit": git_head(repo),
                "schema_version": SCHEMA,
                "semantic_profile_hash": "a" * 64,
                "checksum": checksum or hashlib.sha256(archive.read_bytes()).hexdigest(),
                "artifact_type": "full",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "compatibility": {"schema_version": SCHEMA, "embedding_model": model},
            }
        )
        offer(repo, archive, metadata, signed=signed, branch=branch)

    def offer(repo: Path, archive: Path, metadata: str, *, signed=True, branch="main") -> None:
        with zipfile.ZipFile(root / "artifact.zip", "w") as bundle:
            bundle.write(archive, archive.name)
            bundle.writestr("artifact-metadata.json", metadata)
            if signed:
                bundle.writestr(
                    "artifact-metadata.json.attestation.jsonl",
                    hashlib.sha256(metadata.encode()).hexdigest(),
                )
        item = {
            "id": 1,
            "name": f"index-{branch}",
            "created_at": "2026-01-01T00:00:00Z",
            "workflow_run": {"head_sha": git_head(repo)},
        }
        (root / "item.json").write_text(json.dumps(item))

    return SimpleNamespace(publish=publish, offer=offer, calls=root / "calls", root=root)


def _new_repo(tmp_path: Path, name: str) -> tuple[Path, str]:
    path, repo_id = build_temp_repo(tmp_path, name, seed_files=FILES)
    git(path, "remote", "add", "origin", "https://github.com/owner/repo.git")
    return path, repo_id


@pytest.fixture
def checkout(tmp_path, monkeypatch, github):
    """A clone without any local index."""
    path, _repo_id = _new_repo(tmp_path, "checkout")
    github.publish(path)
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def registered(tmp_path, monkeypatch, github):
    """A registered repository that serves a published generation."""
    path, repo_id = _new_repo(tmp_path, "registered")
    with boot_test_server(tmp_path, [path]) as server:
        result = server.repo_resolver._index_manager.rebuild_repository_index(repo_id)
        assert result.action == "full_index", result
        server.store_registry.shutdown()
        published = Path(server.registry.get(repo_id).index_path)
        assert published.parent == path / ".mcp-index" / "generations"
        # Startup discovery does not look in generations/.
        (path / ".mcp-index" / "current.db").unlink(missing_ok=True)
        github.publish(path)
        monkeypatch.chdir(path)
        yield path


def _download(path: Path) -> bool:
    return IndexDiscovery(path).download_latest_index_for_runtime(
        requested_schema_version=SCHEMA,
        requested_embedding_model=get_settings().semantic_embedding_model,
    )


# ---------------------------------------------------------------------------
# An existing index is never changed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("recover", [False, True])
def test_download_leaves_a_registered_index_alone(registered, github, caplog, recover):
    root = registered / ".mcp-index"
    lock = (root / "writer.lock").stat().st_ino
    before = _snapshot(root)

    with caplog.at_level(logging.WARNING):
        if recover:
            assert not IndexDiscovery(registered).download_recovery_index(branch="main")
        else:
            assert not _download(registered)

    assert _snapshot(root) == before
    assert (root / "writer.lock").stat().st_ino == lock
    assert "mcp-index artifact pull --latest --repository" in caplog.text
    # Refused before anything is requested.
    assert not github.calls.exists()


@pytest.fixture
def startup(monkeypatch):
    """Let the gateway start without its background services."""
    for name in ("SQLiteStore", "EnhancedDispatcher", "MultiRepositoryWatcher", "RefPoller"):
        monkeypatch.setattr(gateway, name, MagicMock())
    for name in (
        "repo_resolver",
        "_repo_registry",
        "_store_registry",
        "sqlite_store",
        "dispatcher",
        "query_cache",
        "bm25_indexer",
        "fuzzy_indexer",
        "hybrid_search",
        "git_index_manager",
    ):
        # Startup assigns these globals; have them restored afterwards.
        monkeypatch.setattr(gateway, name, getattr(gateway, name))
    preflight = SimpleNamespace(status="warning", checks=[])
    monkeypatch.setattr(gateway, "run_startup_preflight", lambda *a, **k: preflight)
    monkeypatch.setattr(gateway, "format_preflight_report", lambda *a, **k: [])


def test_gateway_startup_leaves_a_registered_index_alone(registered, startup, monkeypatch):
    attempts = []
    original = IndexDiscovery.download_latest_index_for_runtime

    def attempt(self, **kwargs):
        attempts.append(original(self, **kwargs))
        return attempts[-1]

    monkeypatch.setattr(IndexDiscovery, "download_latest_index_for_runtime", attempt)
    root = registered / ".mcp-index"
    kept = [root / "writer.lock", *(root / "generations").glob("*.db")]
    assert len(kept) > 1
    before = [path.stat().st_ino for path in kept]

    with TestClient(gateway.app):
        pass

    assert attempts == [False]
    assert [path.stat().st_ino for path in kept if path.exists()] == before
    assert not (root / "code_index.db").exists()


def test_a_gateway_that_loses_the_race_uses_the_installed_index(checkout, startup, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "index_schema_version", SCHEMA)
    monkeypatch.setattr(settings, "strict_index_compatibility", True)
    original = IndexDiscovery.download_latest_index_for_runtime
    attempts = []

    def lose(self, **kwargs):
        # Another gateway completes the same download first.
        assert original(IndexDiscovery(checkout), **kwargs)
        attempts.append(original(self, **kwargs))
        return attempts[-1]

    monkeypatch.setattr(IndexDiscovery, "download_latest_index_for_runtime", lose)
    with TestClient(gateway.app):
        pass

    assert attempts == [False]
    opened = [Path(call.args[0]).resolve() for call in gateway.SQLiteStore.call_args_list]
    assert opened == [checkout.resolve() / ".mcp-index" / "code_index.db"]


def test_a_healthy_index_with_another_schema_is_kept(checkout, github, caplog):
    index = _database(checkout / ".mcp-index" / "code_index.db", "mine")
    before = _snapshot(index.parent)
    with caplog.at_level(logging.WARNING):
        assert not IndexDiscovery(checkout).download_latest_index_for_runtime(
            requested_schema_version="2",
            requested_embedding_model=get_settings().semantic_embedding_model,
        )
    assert _snapshot(index.parent) == before
    assert not github.calls.exists()
    assert f"required=2, found={SCHEMA}" in caplog.text
    warning = next(r.getMessage() for r in caplog.records if "Not downloading" in r.getMessage())
    assert "can be healthy" in warning and "INDEX_SCHEMA_VERSION" in warning
    assert "move" not in warning


def test_download_leaves_an_unregistered_incompatible_index_alone(checkout):
    index = _database(checkout / ".mcp-index" / "code_index.db", "mine")
    with closing(sqlite3.connect(index)) as conn:
        conn.execute("DELETE FROM schema_version")
        conn.commit()
    before = _snapshot(index.parent)
    assert not _download(checkout)
    assert _snapshot(index.parent) == before


def test_a_writer_that_starts_during_the_download_is_respected(checkout, monkeypatch):
    """The writer creates the folder and its lock after the first check passed."""
    held, release = threading.Event(), threading.Event()

    def write():
        with lock_registry.acquire("writer", repo_path=checkout):
            held.set()
            release.wait(WAIT)

    writer = threading.Thread(target=write)
    original = IndexArtifactDownloader._restore_downloaded_payload

    def start_writer(self, *args, **kwargs):
        writer.start()
        assert held.wait(WAIT)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(IndexArtifactDownloader, "_restore_downloaded_payload", start_writer)
    try:
        assert not _download(checkout)
        assert held.is_set()
        names = {p.name for p in (checkout / ".mcp-index").iterdir()}
        assert names == {".gitignore", "writer.lock"}
    finally:
        release.set()
        if writer.ident is not None:
            writer.join(WAIT)


# ---------------------------------------------------------------------------
# Only a verified artifact is installed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("recover", [False, True])
def test_the_log_names_the_installed_archive(checkout, caplog, recover):
    with caplog.at_level(logging.INFO):
        if recover:
            assert IndexDiscovery(checkout).download_recovery_index(branch="main")
        else:
            assert _download(checkout)
    commit = git_head(checkout)
    expected = f"verified index archive index-main: branch main, commit {commit}"
    assert expected in caplog.text


def test_a_verified_artifact_becomes_the_first_index(checkout):
    assert _download(checkout)
    assert _marker(checkout / ".mcp-index" / "code_index.db") == "downloaded"
    assert IndexDiscovery(checkout).get_local_index_path(
        requested_schema_version=SCHEMA,
        requested_embedding_model=get_settings().semantic_embedding_model,
        strict_compatibility=True,
    )
    assert git(checkout, "status", "--porcelain") == ""


@pytest.mark.parametrize("repo", ["owner/repo", "fork/other"])
def test_startup_accepts_only_the_origin_repositorys_signer(checkout, github, repo):
    """``gh repo view`` answers owner/repo, so a fork shows where the name comes from."""
    git(checkout, "remote", "set-url", "origin", f"https://github.com/{repo}.git")
    assert _download(checkout)
    calls = [line.split() for line in github.calls.read_text().splitlines()]
    verified = [call for call in calls if call[:2] == ["attestation", "verify"]]
    assert len(verified) == 1
    [call] = verified

    def option(name):
        return call[call.index(name) + 1]

    assert Path(call[2]).name == "artifact-metadata.json"
    assert option("--repo") == repo
    assert option("--source-ref") == "refs/heads/main"
    assert option("--cert-identity") == (
        f"https://github.com/{repo}/.github/workflows/sign-published-image.yml@refs/heads/main"
    )
    assert "--deny-self-hosted-runners" in call
    requested = [arg for call in calls if call[0] == "api" for arg in call if "/repos/" in arg]
    assert requested and all(path.startswith(f"/repos/{repo}/") for path in requested)


def test_without_the_github_cli_nothing_is_installed(checkout, github, monkeypatch, caplog):
    only_git = github.root / "only-git"
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(only_git))
    before = sorted(p.name for p in checkout.iterdir())
    with caplog.at_level(logging.INFO):
        assert not _download(checkout)
    assert "GitHub CLI not available" in caplog.text
    assert not github.calls.exists()
    assert sorted(p.name for p in checkout.iterdir()) == before


def test_without_a_github_login_nothing_is_installed(checkout, github, caplog):
    (github.root / "logged-out").touch()
    before = sorted(p.name for p in checkout.iterdir())
    assert not _download(checkout)
    assert "Artifact discovery failed for both GitHub backends" in caplog.text
    assert sorted(p.name for p in checkout.iterdir()) == before


@pytest.mark.parametrize("step", ["api /repos/", "/zip", "attestation verify"])
def test_a_github_request_that_times_out_installs_nothing(checkout, github, monkeypatch, step):
    """The real time limits apply, shortened only for the step that hangs."""
    (github.root / "hang").write_text(step)
    shortened = []
    bounded, run = artifact_download._download_bounded, subprocess.run

    def hangs(command):
        found = step in " ".join(map(str, command))
        if found:
            shortened.append(command)
        return found

    def short_bounded(command, target, limit, deadline):
        assert deadline - time.monotonic() <= 300
        return bounded(
            command, target, limit, time.monotonic() + 0.5 if hangs(command) else deadline
        )

    def short_run(command, *args, **kwargs):
        if hangs(command):
            assert kwargs["timeout"] <= 30
            kwargs["timeout"] = 0.5
        return run(command, *args, **kwargs)

    monkeypatch.setattr(artifact_download, "_download_bounded", short_bounded)
    monkeypatch.setattr(subprocess, "run", short_run)
    before = sorted(p.name for p in checkout.iterdir())
    assert not _download(checkout)
    assert shortened
    assert sorted(p.name for p in checkout.iterdir()) == before


def test_recovery_installs_the_requested_commit(checkout):
    assert not IndexDiscovery(checkout).download_recovery_index(commit="b" * 40)
    assert not (checkout / ".mcp-index").exists()
    assert IndexDiscovery(checkout).download_recovery_index(
        branch="main", commit=git_head(checkout)
    )
    assert _marker(checkout / ".mcp-index" / "code_index.db") == "downloaded"


@pytest.mark.parametrize(
    "fault",
    [
        {"signed": False},
        {"branch": "another-branch"},
        {"checksum": "0" * 64},
        {"model": "another-model"},
    ],
    ids=lambda fault: next(iter(fault)),
)
def test_an_artifact_that_cannot_be_verified_changes_nothing(checkout, github, fault):
    github.publish(checkout, **fault)
    before = sorted(p.name for p in checkout.iterdir())
    assert not _download(checkout)
    assert sorted(p.name for p in checkout.iterdir()) == before


def test_a_failed_copy_changes_nothing(checkout, monkeypatch):
    before = sorted(p.name for p in checkout.iterdir())
    original = Path.rename

    def full_disk(self, target):
        if Path(target) == checkout / ".mcp-index":
            raise OSError(28, "No space left on device")
        return original(self, target)

    monkeypatch.setattr(Path, "rename", full_disk)
    assert not _download(checkout)
    assert sorted(p.name for p in checkout.iterdir()) == before


# ---------------------------------------------------------------------------
# With default settings, an archive from the current exporter is usable
# ---------------------------------------------------------------------------


@pytest.fixture
def exported(tmp_path, monkeypatch, github):
    """A clone whose repository offers a text-only archive from the real exporter."""
    source, repo_id = build_temp_repo(
        tmp_path, "source", seed_files={**FILES, "hello.py": "def unusual_greeting():\n    pass\n"}
    )
    with boot_test_server(tmp_path, [source]) as server:
        result = server.repo_resolver._index_manager.rebuild_repository_index(repo_id)
        assert result.action == "full_index", result
        server.store_registry.shutdown()
        index = Path(server.registry.get(repo_id).index_path)
        uploader = IndexArtifactUploader(repo="owner/repo")
        archive, checksum, size = uploader.compress_indexes(
            github.root / "mcp-index-export.tar.gz", repo_path=source, index_path=index
        )
        metadata = uploader.create_metadata(
            checksum, size, tracked_branch="main", commit=git_head(source), index_path=index
        )
    with tarfile.open(archive) as tar:
        assert tar.getnames() == ["current.db"]
    github.offer(source, archive, json.dumps(metadata))

    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(source), str(clone))
    git(clone, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    monkeypatch.chdir(clone)
    for name in ("INDEX_SCHEMA_VERSION", "STRICT_INDEX_COMPATIBILITY", "SEMANTIC_EMBEDDING_MODEL"):
        monkeypatch.delenv(name, raising=False)
    # Read the settings from the environment again, and restore them afterwards.
    monkeypatch.setattr(settings_module, "_settings", None)
    return clone


def test_gateway_startup_uses_a_text_only_export_with_default_settings(
    exported, startup, monkeypatch, caplog
):
    monkeypatch.setattr(gateway, "SQLiteStore", SQLiteStore)
    index = exported / ".mcp-index" / "code_index.db"
    with caplog.at_level(logging.INFO), TestClient(gateway.app) as client:
        store = gateway.sqlite_store
        assert Path(store.db_path).resolve() == index.resolve()
        assert store.search_bm25("unusual_greeting", table="fts_code")
        profiles = client.app.state.profile_hydration["profiles"]
        assert profiles and {p["status"] for p in profiles.values()} == {"missing"}
        entry = SimpleNamespace(path=exported, index_generation=None)
        assert not ReadinessClassifier.classify_semantic_registered(entry, store).ready
    assert "semantic search is not ready" in caplog.text

    # The next start finds the same index without another download.
    settings = get_settings()
    assert IndexDiscovery(exported).get_local_index_path(
        requested_schema_version=settings.index_schema_version,
        requested_embedding_model=settings.semantic_embedding_model,
        strict_compatibility=settings.strict_index_compatibility,
    )


@pytest.mark.parametrize("change", [None, "commit", "edit", "unknown"])
def test_without_a_registry_the_startup_index_must_match_the_checkout(
    exported, startup, monkeypatch, tmp_path, change
):
    monkeypatch.setattr(gateway, "SQLiteStore", SQLiteStore)
    monkeypatch.setattr(gateway, "_startup_index_commit", None, raising=False)
    registry = tmp_path / "damaged.json"
    registry.write_text("{damaged")
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(registry))
    request = SimpleNamespace(headers={}, query_params={})
    index = exported / ".mcp-index" / "code_index.db"
    if change == "unknown":  # Not a downloaded index, so it does not say what it describes.
        assert IndexDiscovery(exported).download_latest_index_for_runtime(
            requested_schema_version=SCHEMA,
            requested_embedding_model=get_settings().semantic_embedding_model,
        )
        (index.parent / "artifact-metadata.json").unlink()

    with TestClient(gateway.app):
        assert gateway.repo_resolver is None
        assert Path(gateway.sqlite_store.db_path).resolve() == index.resolve()
        if change == "commit":
            identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
            git(exported, *identity, "commit", "-q", "--allow-empty", "-m", "later")
        elif change == "edit":
            (exported / "hello.py").write_text("def another():\n    pass\n")
        if change is None:
            assert gateway.get_repo_ctx(request).sqlite_store is gateway.sqlite_store
            answer = asyncio.run(gateway.get_term_statistics("hello", request, None))
            assert "fts5" in answer["statistics"]
            return
        with pytest.raises(gateway.HTTPException) as refused:
            gateway.get_repo_ctx(request)
        with pytest.raises(gateway.HTTPException) as also_refused:
            asyncio.run(gateway.get_term_statistics("hello", request, None))
        assert also_refused.value.status_code == 503
    assert refused.value.status_code == 503
    assert refused.value.detail["safe_fallback"] == "native_search"
    assert "Repair or restore the registry file" in refused.value.detail["remediation"]


def test_an_explicit_schema_version_still_decides(exported, monkeypatch):
    monkeypatch.setenv("INDEX_SCHEMA_VERSION", "2")
    settings = get_settings()
    assert settings.index_schema_version == "2"
    assert not IndexDiscovery(exported).download_latest_index_for_runtime(
        requested_schema_version=settings.index_schema_version,
        requested_embedding_model=settings.semantic_embedding_model,
    )
    assert not (exported / ".mcp-index").exists()


def test_without_a_tracked_branch_nothing_is_downloaded(checkout, github, caplog):
    git(checkout, "checkout", "-q", "--detach")
    git(checkout, "branch", "-q", "-D", "main")
    assert not _download(checkout)
    assert "git remote set-head origin" in caplog.text
    assert not (checkout / ".mcp-index").exists()
    calls = github.calls.read_text() if github.calls.exists() else ""
    assert "api" not in calls


def test_an_install_in_progress_is_not_visible_to_git(checkout, monkeypatch):
    """A killed install leaves its staging folder behind."""
    original = Path.rename
    staged = []

    def observe(self, target):
        if Path(target) == checkout / ".mcp-index":
            staged.extend(checkout.glob(".mcp-restore-*"))
            assert git(checkout, "status", "--porcelain") == ""
        return original(self, target)

    monkeypatch.setattr(Path, "rename", observe)
    assert _download(checkout)
    assert len(staged) == 1 and not staged[0].exists()
