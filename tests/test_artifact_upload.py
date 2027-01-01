"""Tests for P31 artifact upload identity and repo-scoped archive creation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from mcp_server.artifacts.artifact_upload import IndexArtifactUploader
from mcp_server.artifacts.attestation import Attestation, AttestationError
from mcp_server.artifacts.manifest_v2 import LEXICAL_ONLY_SEMANTIC_PROFILE_HASH


@pytest.fixture
def release_backend(monkeypatch):
    monkeypatch.setenv("MCP_ATTESTATION_MODE", "skip")
    uploader = IndexArtifactUploader(repo="synthetic/example")
    releases = {}
    calls = []

    def gh(command, *, deadline):
        calls.append(command)
        if command[:2] == ["gh", "--version"]:
            return "synthetic"
        if command[:2] == ["gh", "api"]:
            from urllib.parse import unquote

            if command[2].endswith("/releases?per_page=100"):
                assert command[3:5] == ["--paginate", "--jq"]
                assert "{name, digest, state}" in command[5]
                return "\n".join(
                    json.dumps({key: release[key] for key in ("tag_name", "draft", "assets")})
                    for release in releases.values()
                    if json.dumps(release["tag_name"]) in command[5]
                )
            tag = unquote(command[2].split("/tags/", 1)[1])
            if releases[tag]["draft"]:
                raise subprocess.CalledProcessError(1, command)
            return json.dumps(releases[tag])
        assert command[:2] == ["gh", "release"]
        operation, tag = command[2:4]
        if operation == "create":
            if tag in releases:
                raise subprocess.CalledProcessError(1, command)
            releases[tag] = {"tag_name": tag, "draft": "--draft" in command, "assets": []}
        elif operation == "upload":
            assert "--clobber" not in command
            paths = command[command.index("--repo") + 2 :]
            for name in paths:
                path = Path(name)
                releases[tag]["assets"].append(
                    {
                        "name": path.name,
                        "state": "uploaded",
                        "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
                    }
                )
        elif operation == "edit":
            assert "--draft=false" in command
            releases[tag]["draft"] = False
        else:
            raise AssertionError(command)
        return ""

    monkeypatch.setattr(uploader, "_run_gh", gh)
    monkeypatch.setattr(subprocess, "Popen", MagicMock(side_effect=AssertionError("Offline test")))
    return uploader, releases, calls


def test_upload_verifies_staged_sidecar_not_replaced_source(tmp_path, release_backend, monkeypatch):
    from datetime import datetime, timezone

    uploader, releases, calls = release_backend
    monkeypatch.setenv("MCP_ATTESTATION_MODE", "enforce")
    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(b"prepared bytes")
    sidecar = tmp_path / "source.jsonl"
    sidecar.write_bytes(b"invalid staged signature")
    attestation = Attestation("", sidecar, "", datetime.now(timezone.utc))
    build = uploader._build_release_asset_bundle

    def replace_source(*args, **kwargs):
        bundle = build(*args, **kwargs)
        sidecar.write_bytes(b"valid replacement signature")
        return bundle

    def verify(metadata, attestation, **kwargs):
        assert attestation.bundle_path != sidecar
        assert attestation.bundle_path.parent == metadata.parent
        if attestation.bundle_path.read_bytes() != b"valid replacement signature":
            raise AttestationError("Invalid staged signature")

    monkeypatch.setattr(uploader, "_build_release_asset_bundle", replace_source)
    monkeypatch.setattr("mcp_server.artifacts.artifact_upload.verify_attestation", verify)
    with pytest.raises(AttestationError, match="Invalid staged signature"):
        uploader.upload_direct(
            archive, {"checksum": uploader._calculate_checksum(archive)}, attestation=attestation
        )
    assert not calls
    assert not releases


def test_repeated_prepared_upload_is_idempotent_across_local_filenames(tmp_path, release_backend):
    from mcp_server.artifacts.artifact_download import _payload_limits

    uploader, releases, calls = release_backend
    for suffix in ("a", "b"):
        archive = tmp_path / f"index-archive-{suffix}.tar.gz"
        archive.write_bytes(b"identical prepared bytes")
        uploader.upload_direct(
            archive,
            {
                "checksum": uploader._calculate_checksum(archive),
                "logical_artifact_id": "index-synthetic-main-commit",
            },
        )
    assert len(releases) == 1
    release = next(iter(releases.values()))
    assert release["draft"] is False
    assert len(release["assets"]) == 3
    assert any(
        command[:2] == ["gh", "api"] and command[2].endswith("/releases?per_page=100")
        for command in calls
    )
    _payload_limits([item["name"] for item in release["assets"]])
    assert sum(command[:3] == ["gh", "release", "upload"] for command in calls) == 1
    assert not list(tmp_path.glob(".mcp-artifact-release-*"))


def test_draft_verification_filters_large_release_listing(tmp_path, release_backend):
    uploader, releases, calls = release_backend
    for number in range(99):
        tag = f"older-{number}"
        releases[tag] = {"tag_name": tag, "draft": False, "assets": [], "body": "x" * 12000}
    assert len(json.dumps(list(releases.values()))) > 1024**2
    archive = tmp_path / "prepared.tar.gz"
    archive.write_bytes(b"prepared")
    uploader.upload_direct(
        archive,
        {"checksum": uploader._calculate_checksum(archive)},
        release_tag="new-draft",
    )
    assert releases["new-draft"]["draft"] is False
    assert any(command[:2] == ["gh", "api"] and "--jq" in command for command in calls)


def test_old_draft_on_later_release_page_is_reused(tmp_path, release_backend):
    uploader, releases, calls = release_backend
    archive = tmp_path / "prepared.tar.gz"
    archive.write_bytes(b"prepared")
    metadata = {"checksum": uploader._calculate_checksum(archive)}
    uploader.upload_direct(archive, metadata, release_tag="old-draft")
    releases["old-draft"]["draft"] = True
    for number in range(101):
        tag = f"newer-{number}"
        releases[tag] = {"tag_name": tag, "draft": False, "assets": []}
    calls.clear()
    uploader.upload_direct(archive, metadata, release_tag="old-draft")
    assert releases["old-draft"]["draft"] is False
    assert not any(command[:3] == ["gh", "release", "create"] for command in calls)
    assert not any(command[:3] == ["gh", "release", "upload"] for command in calls)
    assert not list(tmp_path.glob(".mcp-artifact-release-*"))


def test_identical_complete_draft_can_be_promoted_without_reupload(tmp_path, release_backend):
    uploader, releases, calls = release_backend
    archive = tmp_path / "prepared.tar.gz"
    archive.write_bytes(b"prepared")
    metadata = {"checksum": uploader._calculate_checksum(archive)}
    uploader.upload_direct(archive, metadata, release_tag="index-explicit")
    releases["index-explicit"]["draft"] = True
    calls.clear()
    uploader.upload_direct(archive, metadata, release_tag="index-explicit")
    assert releases["index-explicit"]["draft"] is False
    assert not any(command[:3] == ["gh", "release", "create"] for command in calls)
    assert not any(command[:3] == ["gh", "release", "upload"] for command in calls)
    assert sum(command[:3] == ["gh", "release", "edit"] for command in calls) == 1


@pytest.mark.parametrize("damage", ["extra", "digest", "incomplete", "draft_incomplete"])
def test_existing_release_mismatch_has_no_upload_or_promotion(tmp_path, release_backend, damage):
    uploader, releases, calls = release_backend
    archive = tmp_path / "original.tar.gz"
    archive.write_bytes(b"prepared")
    metadata = {"checksum": uploader._calculate_checksum(archive)}
    uploader.upload_direct(archive, metadata, release_tag="index-explicit")
    release = releases["index-explicit"]
    if damage == "extra":
        release["assets"].append(
            {"name": "unexpected.tar.gz", "state": "uploaded", "digest": "sha256:bad"}
        )
    elif damage == "digest":
        release["assets"][0]["digest"] = "sha256:bad"
    elif damage == "incomplete":
        release["assets"][0]["state"] = "starter"
    elif damage == "draft_incomplete":
        release["draft"] = True
        release["assets"].pop()
    calls.clear()
    with pytest.raises(RuntimeError):
        uploader.upload_direct(archive, metadata, release_tag="index-explicit")
    assert not any(command[:3] == ["gh", "release", "create"] for command in calls)
    assert not any(
        command[:3] in (["gh", "release", "upload"], ["gh", "release", "edit"]) for command in calls
    )


def test_prepared_upload_uses_exact_bytes_without_compression(tmp_path, monkeypatch):
    from mcp_server.artifacts.artifact_upload import _metadata_bytes, build_parser, run_cli

    monkeypatch.setenv("MCP_ATTESTATION_MODE", "skip")
    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(b"already prepared")
    metadata = {"checksum": IndexArtifactUploader(repo="owner/repo")._calculate_checksum(archive)}
    metadata.update(
        {
            "repo_id": "fixture",
            "tracked_branch": "main",
            "commit": "a" * 40,
            "schema_version": "2",
            "semantic_profile_hash": "lexical-only",
            "artifact_type": "full",
            "timestamp": "2026-09-17T00:00:00Z",
            "compatibility": {"schema_version": "2", "embedding_model": None},
        }
    )
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_bytes(_metadata_bytes(metadata))
    args = build_parser().parse_args(
        [
            "--repo",
            "owner/repo",
            "--prepared-archive",
            str(archive),
            "--prepared-metadata",
            str(metadata_path),
        ]
    )
    with patch.object(IndexArtifactUploader, "compress_indexes") as compress:
        with patch.object(IndexArtifactUploader, "upload_direct") as upload:
            assert run_cli(args) == 0
    compress.assert_not_called()
    upload.assert_called_once()
    assert upload.call_args.args == (archive, metadata)
    assert isinstance(upload.call_args.kwargs["attestation"], Attestation)
    assert archive.read_bytes() == b"already prepared"


@pytest.mark.parametrize(
    "remote", ["git@github.com:fixture/widget.git", "https://github.com/fixture/widget"]
)
def test_repository_detection_uses_selected_worktree_and_exact_repo_suffix(
    tmp_path, monkeypatch, remote
):
    import subprocess

    from tests.test_git_index_manager import _make_git_repo

    repo = _make_git_repo(tmp_path)
    subprocess.run(["git", "remote", "add", "origin", remote], cwd=repo, check=True)
    monkeypatch.chdir(tmp_path)
    assert IndexArtifactUploader(repo_path=repo).repo == "fixture/widget"


def test_repository_detection_rejects_github_lookalike_without_disclosing_url(monkeypatch):
    monkeypatch.setattr(
        "mcp_server.artifacts.artifact_upload.subprocess.run",
        lambda *args, **kwargs: MagicMock(
            stdout="https://fixture-user:do-not-log@github.com.invalid/owner/repo.git"
        ),
    )
    with pytest.raises(RuntimeError) as failure:
        IndexArtifactUploader()
    assert "do-not-log" not in str(failure.value)


def test_prepared_upload_rejects_changed_bytes_before_side_effects(tmp_path):
    from mcp_server.artifacts.artifact_upload import build_parser, run_cli

    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(b"changed")
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(json.dumps({"checksum": "wrong"}))
    args = build_parser().parse_args(
        [
            "--repo",
            "owner/repo",
            "--prepared-archive",
            str(archive),
            "--prepared-metadata",
            str(metadata_path),
        ]
    )
    with patch.object(IndexArtifactUploader, "upload_direct") as upload:
        with pytest.raises(ValueError, match="checksum"):
            run_cli(args)
    upload.assert_not_called()


def test_prepare_only_never_uploads_and_preserves_metadata_identity(tmp_path):
    from mcp_server.artifacts.artifact_upload import build_parser, run_cli

    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(b"synthetic")
    destination = tmp_path / "metadata.json"
    args = build_parser().parse_args(
        [
            "--repo",
            "owner/repo",
            "--prepare-only",
            "--output",
            str(archive),
            "--metadata-output",
            str(destination),
            "--commit",
            "abc",
            "--tracked-branch",
            "main",
        ]
    )
    with patch.object(
        IndexArtifactUploader, "compress_indexes", return_value=(archive, "digest", 9)
    ):
        with patch.object(
            IndexArtifactUploader, "create_metadata", return_value={"checksum": "digest"}
        ) as metadata:
            with patch.object(IndexArtifactUploader, "upload_direct") as upload:
                assert run_cli(args) == 0
    upload.assert_not_called()
    assert metadata.call_args.kwargs["commit"] == "abc"
    assert metadata.call_args.kwargs["tracked_branch"] == "main"
    assert json.loads(destination.read_text()) == {"checksum": "digest"}


def test_metadata_only_cannot_hide_prepare_only():
    from mcp_server.artifacts.artifact_upload import build_parser, run_cli

    with pytest.raises(ValueError, match="cannot be combined"):
        run_cli(build_parser().parse_args(["--metadata-only", "--prepare-only"]))


def _sqlite_db(path: Path) -> None:
    from mcp_server.storage.sqlite_store import SQLiteStore

    path.parent.mkdir(parents=True, exist_ok=True)
    SQLiteStore(str(path)).close()


def test_compress_indexes_uses_repo_scoped_current_db(tmp_path: Path):
    repo_path = tmp_path / "repo"
    index_location = repo_path / ".mcp-index"
    _sqlite_db(index_location / "current.db")
    (index_location / ".index_metadata.json").write_text(
        json.dumps({"semantic_profiles": {}}), encoding="utf-8"
    )
    (repo_path / "code_index.db").write_text("legacy", encoding="utf-8")

    uploader = IndexArtifactUploader(repo="owner/repo")
    archive, checksum, size = uploader.compress_indexes(
        tmp_path / "archive.tar.gz",
        secure=True,
        repo_path=repo_path,
        index_location=index_location,
        index_path=index_location / "current.db",
    )

    assert archive.exists()
    assert checksum
    assert size > 0
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
    assert "current.db" in names
    assert "code_index.db" not in names
    assert (
        ".index_metadata.json" not in names
    )  # No fabricated semantic metadata for lexical-only export.


def test_archive_metadata_uses_exported_schema_and_chunk_scheme(tmp_path: Path):
    from mcp_server.artifacts.manifest_v2 import ArtifactManifestV2
    from mcp_server.storage.sqlite_store import current_chunk_id_scheme

    repo = tmp_path / "repo"
    index_path = repo / ".mcp-index" / "current.db"
    _sqlite_db(index_path)
    with sqlite3.connect(index_path) as conn:
        conn.execute("DELETE FROM schema_version WHERE version > 2")
        conn.execute(
            "INSERT INTO index_config(config_key, config_value) VALUES (?, ?)",
            ("chunk_identity_scheme", current_chunk_id_scheme()),
        )
    uploader = IndexArtifactUploader(repo="owner/repo")
    archive, checksum, size = uploader.compress_indexes(
        tmp_path / "archive.tar.gz", repo_path=repo, index_path=index_path
    )
    metadata = uploader.create_metadata(checksum, size, tracked_branch="main", commit="abc")
    assert metadata["schema_version"] == "7"
    assert metadata["manifest_v2"]["chunk_identity_algorithm"] == current_chunk_id_scheme()
    ArtifactManifestV2.from_dict(metadata["manifest_v2"])
    with tarfile.open(archive) as bundle:
        exported_db = tmp_path / "exported.db"
        exported_db.write_bytes(bundle.extractfile("current.db").read())
    with sqlite3.connect(exported_db) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (7,)
        assert conn.execute(
            "SELECT config_value FROM index_config WHERE config_key='chunk_identity_scheme'"
        ).fetchone() == (current_chunk_id_scheme(),)
    with pytest.raises(ValueError, match="disagrees with exported index"):
        uploader.create_metadata(
            checksum, size, tracked_branch="main", commit="abc", schema_version="2"
        )


def test_archive_rejects_future_sqlite_schema(tmp_path: Path):
    repo = tmp_path / "repo"
    index_path = repo / ".mcp-index" / "current.db"
    _sqlite_db(index_path)
    with sqlite3.connect(index_path) as conn:
        conn.execute("INSERT INTO schema_version(version) VALUES (99)")
    uploader = IndexArtifactUploader(repo="owner/repo")
    with pytest.raises(ValueError, match="unsupported SQLite schema"):
        uploader.compress_indexes(
            tmp_path / "archive.tar.gz", repo_path=repo, index_path=index_path
        )


def test_upload_refuses_degraded_generation(tmp_path: Path):
    """#117: a generation that left languages out is never archived for upload."""
    repo = tmp_path / "repo"
    index_path = repo / ".mcp-index" / "current.db"
    _sqlite_db(index_path)
    with sqlite3.connect(index_path) as conn:
        conn.execute(
            "INSERT INTO index_config(config_key, config_value) VALUES (?, ?)",
            (
                "grammar_degradation",
                json.dumps(
                    {
                        "version": 1,
                        "languages": {"rust": {"grammars": ["rust"], "deferred_files": 4}},
                    }
                ),
            ),
        )
    uploader = IndexArtifactUploader(repo="owner/repo")
    with pytest.raises(ValueError, match="coverage is degraded.*rust"):
        uploader.compress_indexes(
            tmp_path / "archive.tar.gz", repo_path=repo, index_path=index_path
        )
    assert not (tmp_path / "archive.tar.gz").exists()


def test_upload_refuses_old_symbol_names(tmp_path: Path):
    """#218: status says that such an index is not uploaded, so the upload agrees."""
    from mcp_server.storage.sqlite_store import SQLiteStore

    store = SQLiteStore(str(tmp_path / "current.db"))
    repository = store.ensure_repository_row(tmp_path)
    file_id = store.store_file(repository, tmp_path / "a.rs", "a.rs", language="rust")
    store.store_symbol(file_id, "struct_item", "struct_item", 1, 1)
    store.close()
    with pytest.raises(ValueError, match="may have stored .* symbols for 1 .*repository status"):
        IndexArtifactUploader(repo="owner/repo").compress_indexes(
            tmp_path / "archive.tar.gz", repo_path=tmp_path, index_path=tmp_path / "current.db"
        )
    assert not (tmp_path / "archive.tar.gz").exists()


def test_metadata_only_rejects_schema_override(tmp_path: Path):
    index_path = tmp_path / "current.db"
    _sqlite_db(index_path)
    uploader = IndexArtifactUploader(repo="owner/repo")
    with pytest.raises(ValueError, match="disagrees with index"):
        uploader.create_metadata(
            "deadbeef",
            123,
            tracked_branch="main",
            commit="abc",
            index_path=index_path,
            schema_version="99",
        )
    with sqlite3.connect(index_path) as conn:
        conn.execute("INSERT INTO schema_version(version) VALUES (99)")
    with pytest.raises(ValueError, match="unsupported SQLite schema"):
        uploader.create_metadata(
            "deadbeef", 123, tracked_branch="main", commit="abc", index_path=index_path
        )


def test_create_metadata_includes_full_p31_identity(tmp_path: Path):
    index_location = tmp_path / ".mcp-index"
    index_location.mkdir()
    (index_location / ".index_metadata.json").write_text(
        json.dumps(
            {
                "semantic_profiles": {
                    "oss_high": {"compatibility_fingerprint": "abc"},
                    "commercial_high": {"compatibility_fingerprint": "def"},
                }
            }
        ),
        encoding="utf-8",
    )

    metadata = IndexArtifactUploader(repo="owner/repo").create_metadata(
        checksum="deadbeef",
        size=123,
        repo_id="repo-id",
        tracked_branch="main",
        commit="abcdef123456",
        schema_version="2",
        index_location=index_location,
    )

    assert metadata["repo_id"] == "repo-id"
    assert metadata["tracked_branch"] == "main"
    assert metadata["branch"] == "main"
    assert metadata["commit"] == "abcdef123456"
    assert metadata["schema_version"] == "2"
    assert metadata["semantic_profile_hash"] != LEXICAL_ONLY_SEMANTIC_PROFILE_HASH
    assert metadata["checksum"] == "deadbeef"
    assert metadata["artifact_type"] == "full"
    assert metadata["manifest_v2"]["repo_id"] == "repo-id"
    assert metadata["manifest_v2"]["tracked_branch"] == "main"


def test_create_metadata_uses_lexical_only_profile_hash_when_no_profiles(tmp_path: Path):
    metadata = IndexArtifactUploader(repo="owner/repo").create_metadata(
        checksum="deadbeef",
        size=123,
        repo_id="repo-id",
        tracked_branch="main",
        commit="abcdef123456",
        schema_version="2",
        index_location=tmp_path / ".mcp-index",
    )

    assert metadata["semantic_profile_hash"] == LEXICAL_ONLY_SEMANTIC_PROFILE_HASH


def test_build_release_asset_bundle_writes_metadata_checksum_and_attestation(tmp_path: Path):
    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(b"archive-bytes")
    attestation_path = tmp_path / "archive.tar.gz.attestation.jsonl"
    attestation_path.write_text('{"bundle":1}\n', encoding="utf-8")
    metadata = {
        "checksum": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "commit": "abcdef123456",
        "logical_artifact_id": "logical-id",
    }

    bundle = IndexArtifactUploader(repo="owner/repo")._build_release_asset_bundle(
        archive,
        metadata,
        attestation=Attestation(
            bundle_url="https://github.com/owner/repo/attestations/1",
            bundle_path=attestation_path,
            subject_digest="deadbeef",
            signed_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        ),
        bundle_dir=tmp_path / "bundle",
    )

    assert bundle.metadata_path.name == "artifact-metadata.json"
    assert (
        json.loads(bundle.metadata_path.read_text(encoding="utf-8"))["checksum"]
        == metadata["checksum"]
    )
    assert (
        bundle.checksum_path.read_text(encoding="utf-8")
        == f"{metadata['checksum']}  index-archive.tar.gz\n"
    )
    assert bundle.attestation_path is not None
    assert bundle.attestation_path.read_text(encoding="utf-8") == '{"bundle":1}\n'
    assert [path.name for path in bundle.asset_paths] == [
        "index-archive.tar.gz",
        "artifact-metadata.json",
        "index-archive.tar.gz.sha256",
        "artifact-metadata.json.attestation.jsonl",
    ]


def test_write_metadata_file_matches_create_metadata_contract(tmp_path: Path):
    index_location = tmp_path / ".mcp-index"
    index_location.mkdir()
    index_path = index_location / "current.db"
    _sqlite_db(index_path)
    (index_location / ".index_metadata.json").write_text(
        json.dumps(
            {
                "semantic_profiles": {
                    "oss_high": {"compatibility_fingerprint": "abc"},
                }
            }
        ),
        encoding="utf-8",
    )

    uploader = IndexArtifactUploader(repo="owner/repo")
    metadata_path = uploader.write_metadata_file(
        checksum="deadbeef",
        size=123,
        output_path=index_location / "artifact-metadata.json",
        repo_id="repo-id",
        tracked_branch="main",
        commit="abcdef123456",
        schema_version="7",
        index_location=index_location,
        index_path=index_path,
    )

    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert payload["repo_id"] == "repo-id"
    assert payload["tracked_branch"] == "main"
    assert payload["commit"] == "abcdef123456"
    assert payload["schema_version"] == "7"
    assert payload["checksum"] == "deadbeef"
    assert payload["artifact_type"] == "full"
    assert (
        payload["compatibility"]["semantic_profiles"]["oss_high"]["compatibility_fingerprint"]
        == "abc"
    )
    assert payload["manifest_v2"]["repo_id"] == "repo-id"
    assert payload["manifest_v2"]["tracked_branch"] == "main"


def test_upload_direct_uses_explicit_release_tag_without_clobber(
    tmp_path: Path, monkeypatch, release_backend
):
    monkeypatch.setenv("MCP_ATTESTATION_MODE", "skip")
    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(b"archive-bytes")
    metadata = {
        "checksum": IndexArtifactUploader(repo="owner/repo")._calculate_checksum(archive),
        "commit": "abcdef123456",
        "logical_artifact_id": "logical-id",
    }
    uploader, releases, calls = release_backend
    uploader.upload_direct(archive, metadata, release_tag="sha-tag")
    upload_call = next(command for command in calls if command[:3] == ["gh", "release", "upload"])
    assert upload_call[3] == "sha-tag"
    assert "--clobber" not in upload_call
    assert releases["sha-tag"]["draft"] is False
    uploaded_names = [Path(arg).name for arg in upload_call if str(arg).startswith("/")]
    assert uploaded_names == [
        "index-archive.tar.gz",
        "artifact-metadata.json",
        "index-archive.tar.gz.sha256",
    ]


def test_unsigned_upload_has_no_github_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_ATTESTATION_MODE", "enforce")
    archive = tmp_path / "prepared.tar.gz"
    archive.write_bytes(b"synthetic archive")
    uploader = IndexArtifactUploader(repo="owner/repo")
    with patch("subprocess.run") as run, pytest.raises(AttestationError):
        uploader.upload_direct(archive, {"checksum": uploader._calculate_checksum(archive)})
    run.assert_not_called()
    assert archive.read_bytes() == b"synthetic archive"
