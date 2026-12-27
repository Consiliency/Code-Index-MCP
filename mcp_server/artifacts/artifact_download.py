"""Download and install Release assets and legacy GitHub Actions index artifacts."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import logging
import os
import re
import select
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import zipfile
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from mcp_server.config.index_folder import keep_out_of_git
from mcp_server.config.settings import get_settings
from mcp_server.core.errors import UnknownSchemaVersionError, record_handled_error

from .attestation import Attestation, verify_attestation
from .freshness import FreshnessVerdict, verify_artifact_freshness
from .integrity_gate import (
    ArtifactIntegrityGateResult,
    validate_artifact_integrity,
    validate_required_metadata_fields,
)
from .manifest_v2 import validate_semantic_profile_hash
from .semantic_profiles import extract_semantic_profile_metadata

logger = logging.getLogger(__name__)
MAX_ACTIONS_ZIP_BYTES = 2 * 1024**3
MAX_ACTIONS_PAYLOAD_BYTES = 2 * 1024**3
MAX_EXTRACTED_INDEX_BYTES = 2 * 1024**3
MAX_INDEX_MEMBERS = 100_000
MAX_IDENTITY_CANDIDATES = 10
CANDIDATE_SEARCH_SECONDS = 600


class ArtifactIdentityMismatch(ValueError):
    """Authenticated artifact metadata does not describe the requested target."""


class ArtifactIncompatible(ValueError):
    """An artifact of the requested target does not fit the local configuration."""


class ArtifactSuperseded(ValueError):
    """The archive was installed, and another writer has already replaced it."""


def _download_bounded(command: List[str], target, limit: int, deadline: float) -> None:
    """Stream a CLI response within a shared deadline and reap it on every exit."""
    if deadline <= time.monotonic():
        raise subprocess.TimeoutExpired(command, 0)
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        assert process.stdout is not None
        try:
            received = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    raise subprocess.TimeoutExpired(command, 300)
                chunk = os.read(process.stdout.fileno(), 1024 * 1024)
                if not chunk:
                    break
                received += len(chunk)
                if received > limit:
                    raise ValueError("Artifact response exceeds the download size limit")
                target.write(chunk)
            returncode = process.wait(timeout=max(0, deadline - time.monotonic()))
            if returncode:
                raise subprocess.CalledProcessError(returncode, command)
        except BaseException:
            process.kill()
            process.wait()
            raise


def _payload_limits(names: List[str]) -> Dict[str, int]:
    archives = [
        name for name in names if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.tar\.gz", name)
    ]
    if (
        not 2 <= len(names) <= 4
        or len(set(names)) != len(names)
        or len(archives) != 1
        or "artifact-metadata.json" not in names
    ):
        raise ValueError("Artifact has an ambiguous payload")
    limits = {
        archives[0]: MAX_ACTIONS_PAYLOAD_BYTES,
        "artifact-metadata.json": 1024**2,
        "artifact-metadata.json.attestation.jsonl": 4 * 1024**2,
        archives[0] + ".sha256": 1024,
    }
    if any(name not in limits for name in names):
        raise ValueError("Artifact contains an invalid member")
    return limits


@dataclass
class ArtifactDownloadResult:
    artifact: Optional[Dict[str, Any]] = None
    installed_items: Optional[List[str]] = None
    validation_reasons: Optional[List[str]] = None


class IndexArtifactDownloader:
    """Restore signed index payloads from GitHub Releases or legacy Actions artifacts."""

    def __init__(
        self,
        repo: Optional[str] = None,
        token: Optional[str] = None,
        *,
        index_manager=None,
        registry=None,
        repo_path: Path | str | None = None,
    ):
        self.repo = repo or (
            self._detect_repository(repo_path)
            if repo_path is not None
            else self._detect_repository()
        )
        self.token = token or os.environ.get("GITHUB_TOKEN", "")
        self.api_base = f"https://api.github.com/repos/{self.repo}"
        self._index_manager = index_manager
        self._registry = registry
        if not self.token:
            print("⚠️  No GitHub token found. Using gh CLI for authentication.")

    def _detect_repository(self, repo_path: Path | str | None = None) -> str:
        from .artifact_upload import IndexArtifactUploader

        return IndexArtifactUploader._detect_repository(self, repo_path)

    def _registered_owner(self, repo_id):
        from mcp_server.storage.repository_registry import RepositoryRegistry

        if self._index_manager is not None:
            registry = self._index_manager.registry
        else:
            if self._registry is None:
                self._registry = RepositoryRegistry()
            registry = self._registry
        owner = registry.get(repo_id)
        if owner is None:
            raise ValueError("Artifact destination is not registered")
        return owner

    def list_artifacts(self, name_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        print("🔍 Fetching available artifacts...")
        actions = io.BytesIO()
        available = 0
        try:
            _download_bounded(
                [
                    "gh",
                    "api",
                    f"/repos/{self.repo}/actions/artifacts",
                    "--paginate",
                    "--jq",
                    ".artifacts[]",
                ],
                actions,
                8 * 1024**2,
                time.monotonic() + 60,
            )
            available += 1
        except FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired:
            actions = io.BytesIO()

        artifacts = []
        for count, line in enumerate(actions.getvalue().decode("utf-8").splitlines(), 1):
            if count > 10_000:
                raise ValueError("Artifact discovery exceeds the item limit")
            if not line:
                continue
            artifact = json.loads(line)
            # Like releases, only what this repository's own workflow runs produced counts.
            # GitHub gives both IDs; one alone (a deleted fork) or no run at all does not match.
            run = artifact.get("workflow_run", {})
            if run is None or run.get("head_repository_id") != run.get("repository_id"):
                continue
            if not artifact.get("expired") and artifact["name"].startswith(
                ("index-", "mcp-index-")
            ):
                if not name_filter or name_filter in artifact["name"]:
                    artifact["artifact_backend"] = "github_actions"
                    artifacts.append(artifact)

        releases = io.BytesIO()
        try:
            _download_bounded(
                ["gh", "api", f"/repos/{self.repo}/releases", "--paginate", "--jq", ".[]"],
                releases,
                8 * 1024**2,
                time.monotonic() + 60,
            )
            available += 1
        except FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired:
            releases = io.BytesIO()
            if not available:
                raise RuntimeError("Artifact discovery failed for both GitHub backends") from None
        for count, line in enumerate(releases.getvalue().decode("utf-8").splitlines(), 1):
            if count > 10_000:
                raise ValueError("Release discovery exceeds the item limit")
            if not line:
                continue
            release = json.loads(line)
            tag = release["tag_name"]
            assets = release.get("assets", [])
            names = {asset["name"] for asset in assets}
            if (
                release.get("draft")
                or not tag.startswith(("index-", "mcp-index-"))
                or (name_filter and name_filter not in tag)
                or "artifact-metadata.json" not in names
                or not any(name.endswith(".tar.gz") for name in names)
            ):
                continue
            artifacts.append(
                {
                    "id": f"release:{tag}",
                    "name": tag,
                    "release_tag": tag,
                    "artifact_backend": "github_release",
                    "created_at": release.get("published_at") or release["created_at"],
                    "size_in_bytes": sum(asset["size"] for asset in assets),
                    "workflow_run": {"head_sha": release.get("target_commitish") or "HEAD"},
                }
            )

        artifacts.sort(key=lambda item: item["created_at"], reverse=True)
        return artifacts

    def download_artifact(
        self,
        artifact_id: int,
        output_dir: Path,
        *,
        repo_id: Optional[str] = None,
        tracked_branch: Optional[str] = None,
        target_commit: Optional[str] = None,
        semantic_profile_hash: Optional[str] = None,
        allow_unsafe: bool = False,
    ) -> Path:
        print(f"📥 Downloading artifact {artifact_id}...")
        temp_dir = Path(tempfile.mkdtemp())
        try:
            with (temp_dir / "artifact.zip").open("xb") as zip_file:
                command = ["gh", "api", f"/repos/{self.repo}/actions/artifacts/{artifact_id}/zip"]
                _download_bounded(command, zip_file, MAX_ACTIONS_ZIP_BYTES, time.monotonic() + 300)
            self._extract_actions_artifact_zip(temp_dir)
            return self._restore_downloaded_payload(
                temp_dir,
                output_dir,
                repo_id=repo_id,
                tracked_branch=tracked_branch,
                target_commit=target_commit,
                semantic_profile_hash=semantic_profile_hash,
                allow_unsafe=allow_unsafe,
            )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _extract_actions_artifact_zip(self, temp_dir: Path) -> None:
        archive_path = temp_dir / "artifact.zip"
        if archive_path.stat().st_size > MAX_ACTIONS_ZIP_BYTES:
            raise ValueError("Actions artifact ZIP exceeds the download limit")
        with zipfile.ZipFile(archive_path, "r") as zip_ref:
            members = zip_ref.infolist()
            names = [member.filename for member in members]
            limits = _payload_limits(names)
            if sum(member.file_size for member in members) > MAX_ACTIONS_PAYLOAD_BYTES:
                raise ValueError("Actions artifact ZIP exceeds the expanded-size limit")
            for member in members:
                if (
                    member.filename not in limits
                    or member.file_size > limits.get(member.filename, 0)
                    or member.is_dir()
                    or member.flag_bits & 1
                    or stat.S_IFMT(member.external_attr >> 16) not in {0, stat.S_IFREG}
                    or (temp_dir / member.filename).exists()
                    or (temp_dir / member.filename).is_symlink()
                ):
                    raise ValueError("Actions artifact ZIP contains an invalid member")
            for member in members:
                with (
                    zip_ref.open(member) as source,
                    (temp_dir / member.filename).open("xb") as target,
                ):
                    shutil.copyfileobj(source, target, length=1024 * 1024)

    def download_release_artifact(
        self,
        release_tag: str,
        output_dir: Path,
        *,
        repo_id: Optional[str] = None,
        tracked_branch: Optional[str] = None,
        target_commit: Optional[str] = None,
        semantic_profile_hash: Optional[str] = None,
        allow_unsafe: bool = False,
    ) -> Path:
        print(f"📥 Downloading release artifact {release_tag}...")
        temp_dir = Path(tempfile.mkdtemp())
        try:
            deadline = time.monotonic() + 300
            with tempfile.TemporaryFile() as response:
                _download_bounded(
                    ["gh", "release", "view", release_tag, "--repo", self.repo, "--json", "assets"],
                    response,
                    1024**2,
                    deadline,
                )
                response.seek(0)
                assets = json.load(response)["assets"]
            names = [asset["name"] for asset in assets]
            limits = _payload_limits(names)
            if (
                any(
                    type(asset["size"]) is not int
                    or not 0 <= asset["size"] <= limits[asset["name"]]
                    for asset in assets
                )
                or sum(asset["size"] for asset in assets) > MAX_ACTIONS_PAYLOAD_BYTES
            ):
                raise ValueError("Release assets exceed the payload size limit")
            remaining = MAX_ACTIONS_PAYLOAD_BYTES
            for name in names:
                with (temp_dir / name).open("xb") as target:
                    _download_bounded(
                        [
                            "gh",
                            "release",
                            "download",
                            release_tag,
                            "--repo",
                            self.repo,
                            "--pattern",
                            name,
                            "--output",
                            "-",
                        ],
                        target,
                        min(remaining, limits[name]),
                        deadline,
                    )
                    remaining -= target.tell()
            return self._restore_downloaded_payload(
                temp_dir,
                output_dir,
                repo_id=repo_id,
                tracked_branch=tracked_branch,
                target_commit=target_commit,
                semantic_profile_hash=semantic_profile_hash,
                allow_unsafe=allow_unsafe,
            )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _locate_download_payload(
        self, payload_dir: Path
    ) -> Tuple[Path, Path, Optional[Path], Optional[Path]]:
        files = list(payload_dir.iterdir())
        archives = [file for file in files if file.name.endswith(".tar.gz")]
        checksums = [file for file in files if file.name.endswith(".sha256")]
        attestations = [file for file in files if file.name.endswith(".attestation.jsonl")]
        metadata_path = payload_dir / "artifact-metadata.json"
        if len(archives) != 1 or len(checksums) > 1 or len(attestations) > 1:
            raise ValueError("Artifact payload has missing or ambiguous archive/sidecars")
        if not metadata_path.is_file():
            raise ValueError("Artifact metadata file is required but missing")
        selected = [*archives, metadata_path, *checksums, *attestations]
        if any(file.is_symlink() or not file.is_file() for file in selected):
            raise ValueError("Artifact payload requires regular files")
        return (
            archives[0],
            metadata_path,
            next(iter(checksums), None),
            next(iter(attestations), None),
        )

    def _restore_downloaded_payload(
        self,
        payload_dir: Path,
        output_dir: Path,
        *,
        repo_id: Optional[str] = None,
        tracked_branch: Optional[str] = None,
        target_commit: Optional[str] = None,
        semantic_profile_hash: Optional[str] = None,
        allow_unsafe: bool = False,
    ) -> Path:
        archive_path, metadata_path, checksum_path, attestation_path = (
            self._locate_download_payload(payload_dir)
        )

        att = Attestation(
            bundle_url="",
            bundle_path=attestation_path,
            subject_digest="",
            signed_at=datetime.now(timezone.utc),
        )
        # The signed metadata binds identity and the archive checksum together.
        verify_attestation(metadata_path, att, expected_repo=self.repo, gh_cmd="gh")
        metadata_bytes = metadata_path.read_bytes()
        metadata = json.loads(metadata_bytes)
        gate_result = self._run_integrity_gate(metadata, archive_path, checksum_path)
        if metadata.get("artifact_type") == "delta" or metadata.get("delta_from"):
            raise ValueError(
                "Delta restore requires an authenticated base chain; download a full snapshot"
            )
        if gate_result.manifest_v2_validated:
            print("✅ Manifest v2 verified")

        identity_reasons = self.validate_artifact_identity(
            metadata,
            repo_id=repo_id,
            tracked_branch=tracked_branch,
            target_commit=target_commit,
            semantic_profile_hash=semantic_profile_hash,
            any_clone=True,
        )
        if identity_reasons and not allow_unsafe:
            raise ArtifactIdentityMismatch(
                "Artifact identity validation failed: " + "; ".join(identity_reasons)
            )
        if identity_reasons:
            logger.warning(
                "Unsafe artifact identity override accepted: %s",
                "; ".join(identity_reasons),
            )

        compatible, issues = self.check_compatibility(metadata)
        if not compatible:
            raise ArtifactIncompatible(
                "Artifact compatibility validation failed: " + "; ".join(issues)
            )

        print("📦 Extracting index files...")
        if output_dir.is_symlink():
            raise ValueError("Artifact output must not be a symbolic link")
        output_dir.mkdir(parents=True, exist_ok=True)
        extracted = Path(tempfile.mkdtemp(prefix="verified-", dir=output_dir))
        try:
            deadline = time.monotonic() + 300
            # Bound gzip expansion, including TAR headers, before parsing any members.
            with tempfile.TemporaryFile(dir=output_dir) as expanded:
                with gzip.open(archive_path, "rb") as compressed:
                    while chunk := compressed.read(1024 * 1024):
                        if time.monotonic() > deadline:
                            raise TimeoutError("Artifact expansion exceeded the time limit")
                        if expanded.tell() + len(chunk) > MAX_EXTRACTED_INDEX_BYTES:
                            raise ValueError("Artifact exceeds the expanded size limit")
                        expanded.write(chunk)
                expanded.seek(0)
                with tarfile.open(fileobj=expanded, mode="r:") as tar:
                    names: set[str] = set()
                    total = 0
                    for member in tar:
                        if time.monotonic() > deadline:
                            raise TimeoutError("Artifact extraction exceeded the time limit")
                        name = Path(member.name).as_posix()
                        total += member.size
                        if len(names) >= MAX_INDEX_MEMBERS or total > MAX_EXTRACTED_INDEX_BYTES:
                            raise ValueError("Artifact exceeds the member or expanded size limit")
                        if (
                            name in names
                            or member.size < 0
                            or member.issparse()
                            or not self._validate_tar_member(member, extracted)
                            or name == "artifact-metadata.json"
                        ):
                            raise ValueError(f"Unsafe archive member blocked: {member.name}")
                        names.add(name)
                        tar.extract(member, extracted, set_attrs=False)  # nosec B202 - owned output
            with (extracted / "artifact-metadata.json").open("xb") as handle:
                handle.write(metadata_bytes)
            self._validate_extracted_index_identity(extracted, metadata)
            return extracted
        except BaseException:
            shutil.rmtree(extracted)
            raise

    def _calculate_checksum(self, file_path: Path) -> str:
        sha256 = hashlib.sha256()
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(8192), b""):
                sha256.update(chunk)
        return sha256.hexdigest()

    def _validate_extracted_index_identity(self, extracted: Path, metadata: Dict[str, Any]) -> None:
        manifest = metadata.get("manifest_v2") or metadata.get("artifact_manifest_v2")
        if not isinstance(manifest, dict):
            return
        database = extracted / "current.db"
        if not database.is_file():
            raise ValueError("Manifest artifact has no current.db")
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            from mcp_server.storage.sqlite_store import evaluate_chunk_scheme

            status, marker, target = evaluate_chunk_scheme(conn)
        if str(version) != str(manifest["schema_version"]):
            raise ValueError("Manifest schema version disagrees with exported index")
        if (
            status in {"rebuilding", "missing_marker"}
            or (marker or target) != manifest["chunk_identity_algorithm"]
        ):
            raise ValueError("Manifest chunk identity disagrees with exported index")

    def check_compatibility(self, metadata: Dict[str, Any]) -> Tuple[bool, List[str]]:
        from mcp_server.storage.sqlite_store import SQLiteStore

        supported_schemas = tuple(
            str(version) for version in range(1, SQLiteStore.SCHEMA_VERSION + 1)
        )
        issues = []
        compatibility = metadata.get("compatibility", {})
        artifact_model = compatibility.get("embedding_model")
        artifact_schema = str(compatibility.get("schema_version"))
        artifact_profiles = extract_semantic_profile_metadata(compatibility)

        required_schema = os.environ.get("INDEX_SCHEMA_VERSION") or str(SQLiteStore.SCHEMA_VERSION)
        if artifact_schema not in supported_schemas:
            raise UnknownSchemaVersionError(
                f"Artifact schema version {artifact_schema!r} is unknown; "
                f"supported: {supported_schemas}"
            )
        if required_schema not in supported_schemas:
            raise UnknownSchemaVersionError(
                f"Required schema version {required_schema!r} is unknown"
            )
        if int(artifact_schema) > int(required_schema):
            issues.append("Artifact schema is newer than the required SQLite schema")
        # Older database versions are upgraded by SQLiteStore on admission.

        if artifact_profiles and not get_settings().semantic_search_enabled:
            issues.append("The artifact contains embeddings, but semantic search is off here")
        elif artifact_profiles:
            try:
                requested_profiles = self._get_requested_semantic_profiles()
                if requested_profiles:
                    overlap = sorted(set(requested_profiles).intersection(artifact_profiles))
                    compatible_profiles = []
                    mismatched_profiles = []
                    for profile_id in overlap:
                        expected = requested_profiles.get(profile_id)
                        discovered = artifact_profiles[profile_id].get(
                            "compatibility_fingerprint"
                        ) or artifact_profiles[profile_id].get("compatibility_hash")
                        if expected and discovered and expected != discovered:
                            mismatched_profiles.append(profile_id)
                        else:
                            compatible_profiles.append(profile_id)

                    if not compatible_profiles:
                        if mismatched_profiles:
                            issues.append(
                                "Semantic profile fingerprint mismatch for profiles: "
                                + ", ".join(mismatched_profiles)
                            )
                        else:
                            issues.append(
                                "No compatible semantic profiles found: artifact has "
                                + ", ".join(sorted(artifact_profiles))
                                + "; local config expects "
                                + ", ".join(sorted(requested_profiles))
                            )
            except Exception as exc:
                record_handled_error(__name__, exc)
                issues.append("Local semantic profile configuration is unavailable")
        elif artifact_model:
            try:
                current_model = get_settings().semantic_embedding_model
                if artifact_model != current_model:
                    issues.append(
                        f"Embedding model mismatch: artifact={artifact_model}, current={current_model}"
                    )
            except Exception as exc:
                record_handled_error(__name__, exc)
                issues.append("Local embedding model configuration is unavailable")

        return len(issues) == 0, issues

    def _get_requested_semantic_profiles(self) -> Dict[str, Optional[str]]:
        """Return locally configured semantic profile fingerprints, if available."""
        try:
            settings = get_settings()
            profiles = settings.get_semantic_profiles_config()
            requested: Dict[str, Optional[str]] = {}
            for profile_id, payload in profiles.items():
                if not isinstance(profile_id, str) or not isinstance(payload, dict):
                    continue
                requested[profile_id] = str(payload.get("compatibility_fingerprint", "")) or None

            if any(value for value in requested.values()):
                return requested

            from .semantic_profiles import SemanticProfileRegistry

            registry = SemanticProfileRegistry.from_raw(
                profiles,
                settings.get_semantic_default_profile(),
                tool_version=settings.app_version,
            )
            return {
                profile_id: profile.compatibility_fingerprint
                for profile_id, profile in registry.list().items()
            }
        except Exception as exc:
            record_handled_error(__name__, exc)
            return {}

    def find_best_artifact(self, artifacts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        print("\n🔎 Finding best compatible artifact...")
        promoted = [artifact for artifact in artifacts if "-promoted" in artifact["name"]]
        if promoted:
            return promoted[0]
        default_branch = [
            artifact
            for artifact in artifacts
            if artifact["name"].startswith("mcp-index-")
            and not artifact["name"].startswith("mcp-index-pr-")
        ]
        if default_branch:
            return default_branch[0]
        return artifacts[0] if artifacts else None

    def find_recovery_artifact(
        self,
        artifacts: List[Dict[str, Any]],
        branch: Optional[str],
        commit: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        return next(iter(self._recovery_candidates(artifacts, branch, commit)), None)

    def _recovery_candidates(
        self,
        artifacts: List[Dict[str, Any]],
        branch: Optional[str],
        commit: Optional[str],
    ) -> List[Dict[str, Any]]:
        """Return every artifact whose name or run matches, in the order to try them."""
        selected = artifacts
        if branch:
            selected = [
                artifact
                for artifact in selected
                if branch in artifact.get("name", "")
                or artifact.get("workflow_run", {}).get("head_branch") == branch
            ]
        if commit:
            short_commit = commit[:8]
            selected = [
                artifact
                for artifact in selected
                if commit in artifact.get("name", "")
                or short_commit in artifact.get("name", "")
                or artifact.get("workflow_run", {}).get("head_sha", "") == commit
            ]
        return sorted(selected, key=lambda artifact: "-promoted" not in artifact["name"])

    def validate_artifact_identity(
        self,
        metadata: Dict[str, Any],
        *,
        repo_id: Optional[str] = None,
        tracked_branch: Optional[str] = None,
        target_commit: Optional[str] = None,
        semantic_profile_hash: Optional[str] = None,
        any_clone: bool = False,
    ) -> List[str]:
        """Validate artifact identity metadata against expected repository state.

        ``repo_id`` names one local clone. With ``any_clone``, an artifact of the
        same GitHub repository is also accepted when another clone published it.
        """
        from mcp_server.storage.sqlite_store import SQLiteStore

        reasons = validate_required_metadata_fields(metadata)
        actual_repo_id = metadata.get("repo_id")
        actual_branch = metadata.get("tracked_branch") or metadata.get("branch")
        actual_commit = metadata.get("commit") or metadata.get("target_commit")
        actual_schema = metadata.get("schema_version") or metadata.get("compatibility", {}).get(
            "schema_version"
        )
        actual_profile_hash = metadata.get("semantic_profile_hash")

        if "source_repository" in metadata:
            source = metadata["source_repository"]
            if not isinstance(source, str) or source.casefold() != self.repo.casefold():
                reasons.append(f"source_repository mismatch: expected={self.repo}")
            elif any_clone:
                repo_id = None  # The integrity gate binds the manifest to actual_repo_id.
        if repo_id and actual_repo_id != repo_id:
            reasons.append(f"repo_id mismatch: expected={repo_id}, actual={actual_repo_id}")
        if tracked_branch and actual_branch != tracked_branch:
            reasons.append(
                f"tracked_branch mismatch: expected={tracked_branch}, actual={actual_branch}"
            )
        if target_commit and actual_commit != target_commit:
            reasons.append(f"commit mismatch: expected={target_commit}, actual={actual_commit}")
        if semantic_profile_hash and actual_profile_hash != semantic_profile_hash:
            reasons.append(
                "semantic_profile_hash mismatch: "
                f"expected={semantic_profile_hash}, actual={actual_profile_hash}"
            )
        if actual_profile_hash and not validate_semantic_profile_hash(str(actual_profile_hash)):
            reasons.append(f"malformed semantic_profile_hash: {actual_profile_hash}")
        if actual_schema is not None:
            if str(actual_schema) not in {
                str(version) for version in range(1, SQLiteStore.SCHEMA_VERSION + 1)
            }:
                reasons.append(f"unknown schema_version: {actual_schema}")

        manifest = metadata.get("manifest_v2") or metadata.get("artifact_manifest_v2")
        if isinstance(manifest, dict):
            manifest_branch = manifest.get("tracked_branch") or manifest.get("branch")
            checks = [
                ("manifest repo_id", repo_id, manifest.get("repo_id")),
                ("manifest tracked_branch", tracked_branch, manifest_branch),
                ("manifest commit", target_commit, manifest.get("commit")),
                (
                    "manifest semantic_profile_hash",
                    semantic_profile_hash,
                    manifest.get("semantic_profile_hash"),
                ),
            ]
            for label, expected, actual in checks:
                if expected and actual != expected:
                    reasons.append(f"{label} mismatch: expected={expected}, actual={actual}")

        return reasons

    def _run_integrity_gate(
        self,
        metadata: Dict[str, Any],
        archive_path: Path,
        checksum_path: Optional[Path],
    ) -> ArtifactIntegrityGateResult:
        gate_result = validate_artifact_integrity(
            metadata=metadata,
            archive_path=archive_path,
            checksum_path=checksum_path,
        )
        if not gate_result.passed:
            raise ValueError("Artifact integrity gate failed: " + "; ".join(gate_result.reasons))
        print("✅ Integrity gate passed")
        return gate_result

    def _validate_metadata(self, metadata: Dict[str, Any]) -> Optional[str]:
        reasons = validate_required_metadata_fields(metadata)
        return reasons[0] if reasons else None

    def _is_within_directory(self, base_dir: Path, candidate_path: Path) -> bool:
        try:
            candidate_path.resolve().relative_to(base_dir.resolve())
            return True
        except ValueError:
            return False

    def _validate_tar_member(self, member: tarfile.TarInfo, extraction_dir: Path) -> bool:
        if (
            not (member.isfile() or member.isdir())
            or Path(member.name).is_absolute()
            or ".." in Path(member.name).parts
        ):
            return False
        target_path = extraction_dir / member.name
        if not self._is_within_directory(extraction_dir, target_path):
            return False
        return True

    def install_indexes(
        self,
        source_dir: Path,
        index_location: Path | str | None = None,
        index_path: Path | str | None = None,
        backup: bool = True,
    ) -> List[str]:
        """Hydrate a fresh staging destination; never replace a live generation.

        The legacy backup argument is retained for caller compatibility. Existing
        resources require generation publication, not an in-place backup/restore.
        """
        index_root = Path(index_location) if index_location is not None else Path(".mcp-index")
        target_db = Path(index_path) if index_path is not None else index_root / "current.db"
        if target_db.parent.resolve() != index_root.resolve():
            raise ValueError("Artifact staging database must be inside its index directory")
        if any(
            (source_dir / name).exists()
            for name in ("semantic-vectors.jsonl", "vector_index.qdrant")
        ):
            raise ValueError("Semantic artifacts require registered generation admission")
        install_map = {
            "current.db": target_db,
            "code_index.db": target_db,
            ".index_metadata.json": index_root / ".index_metadata.json",
            "artifact-metadata.json": index_root / "artifact-metadata.json",
        }
        sources = [item for item in source_dir.iterdir() if item.name in install_map]
        databases = [item for item in sources if item.name in {"current.db", "code_index.db"}]
        if len(databases) != 1 or not databases[0].is_file():
            raise ValueError("Artifact staging requires exactly one SQLite database")
        destinations = set(install_map.values()) | {
            Path(f"{target_db}-wal"),
            Path(f"{target_db}-shm"),
        }
        if (
            index_root.exists()
            or index_root.is_symlink()
            or any(path.exists() or path.is_symlink() for path in destinations)
        ):
            raise FileExistsError(
                "Artifact installation requires an unused staging destination; "
                "register the repository and use --repository for generation-safe recovery"
            )
        for item in sources:
            if item.is_symlink() or (
                item.is_dir() and any(child.is_symlink() for child in item.rglob("*"))
            ):
                raise ValueError("Artifact staging does not accept symbolic links")

        index_root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".mcp-restore-", dir=index_root.parent) as staging:
            # A killed install can leave this folder behind; keep it out of Git and the index.
            (Path(staging) / ".gitignore").write_text("*\n", encoding="utf-8")
            stage = Path(staging) / "index"
            stage.mkdir()
            for item in sources:
                dest = stage / install_map[item.name].name
                with item.open("rb") as reader, dest.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)
                    writer.flush()
                    os.fsync(writer.fileno())
            with closing(
                sqlite3.connect((stage / target_db.name).resolve().as_uri() + "?mode=ro", uri=True)
            ) as connection:
                if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("Artifact staging database failed integrity validation")
                if connection.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("Artifact staging database has invalid references")
                semantic_table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_points'"
                ).fetchone()
                if (
                    semantic_table
                    and connection.execute("SELECT 1 FROM semantic_points LIMIT 1").fetchone()
                ):
                    raise ValueError("Semantic artifacts require registered generation admission")
            directory = os.open(stage, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            if index_root.exists() or index_root.is_symlink():
                raise FileExistsError(
                    "Artifact installation requires an unused staging destination; "
                    "register the repository and use --repository for generation-safe recovery"
                )
            stage.rename(index_root)
            keep_out_of_git(index_root)
            directory = os.open(index_root.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return [str(install_map[item.name]) for item in sources]

    def download_selected_artifact(
        self,
        artifact: Dict[str, Any],
        *,
        output_dir: Path,
        backup: bool = True,
        repo_id: Optional[str] = None,
        repo_path: Path | str | None = None,
        tracked_branch: Optional[str] = None,
        target_commit: Optional[str] = None,
        index_location: Path | str | None = None,
        index_path: Path | str | None = None,
        semantic_profile_hash: Optional[str] = None,
        allow_unsafe: bool = False,
        expected_owner=None,
    ) -> ArtifactDownloadResult:
        if allow_unsafe and repo_id is not None:
            raise ValueError(
                "Registered generations require artifact identity and freshness verification"
            )
        if repo_id is not None and expected_owner is None:
            expected_owner = self._registered_owner(repo_id)
        try:
            release = artifact.get("artifact_backend") == "github_release"
            download = self.download_release_artifact if release else self.download_artifact
            extracted_dir = download(
                artifact["release_tag"] if release else artifact["id"],
                output_dir,
                repo_id=repo_id,
                tracked_branch=tracked_branch,
                target_commit=target_commit,
                semantic_profile_hash=semantic_profile_hash,
                allow_unsafe=allow_unsafe,
            )
        except (subprocess.CalledProcessError, urllib.error.URLError, RuntimeError) as exc:
            logger.warning(
                "GitHub outage detected, keeping local index (artifact download failed: %s)",
                type(exc).__name__,
            )
            return ArtifactDownloadResult(artifact=artifact, installed_items=[])

        # Freshness gate — between metadata-load and install_indexes.
        meta_path = extracted_dir / "artifact-metadata.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception as exc:
                record_handled_error(__name__, exc)
                meta = {}
        else:
            meta = {}

        max_age_days = int(os.environ.get("MCP_ARTIFACT_MAX_AGE_DAYS", "14"))
        head_commit = artifact.get("workflow_run", {}).get("head_sha", "HEAD")
        if target_commit:
            head_commit = target_commit
        verdict = verify_artifact_freshness(meta, head_commit, max_age_days, repo_path=repo_path)
        rejected_reasons: List[str] = []
        if verdict is not FreshnessVerdict.FRESH:
            rejected_reasons.append(f"freshness verdict: {verdict.value}")
            if not allow_unsafe:
                raise ValueError(
                    "Artifact freshness validation failed: " + "; ".join(rejected_reasons)
                )
            logger.warning(
                "Unsafe artifact freshness override accepted: %s",
                "; ".join(rejected_reasons),
            )

        if repo_id is not None:
            if rejected_reasons:
                raise ValueError(
                    "Mismatched artifacts cannot be admitted as registered generations"
                )
            if "source_repository" in meta:
                # It can come from another clone, so check the destination's own origin too.
                origin = self._detect_repository(expected_owner.path)
                if origin.casefold() != self.repo.casefold():
                    raise ArtifactIdentityMismatch(
                        "The registered repository is not a clone of the artifact's repository"
                    )
            installed_items = self._install_verified_generation(
                repo_id, extracted_dir, head_commit, repo_path, expected_owner=expected_owner
            )
        else:
            installed_items = self.install_indexes(
                extracted_dir,
                index_location=index_location,
                index_path=index_path,
                backup=backup,
            )
        return ArtifactDownloadResult(
            artifact=artifact,
            installed_items=installed_items,
            validation_reasons=rejected_reasons,
        )

    def _install_verified_generation(
        self, repo_id: str, extracted: Path, commit: str, repo_path, *, expected_owner=None
    ) -> List[str]:
        from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
        from mcp_server.storage.git_index_manager import GitAwareIndexManager
        from mcp_server.storage.repository_registry import RepositoryRegistry

        manager = self._index_manager
        owned = manager is None
        dispatcher = None
        if expected_owner is None:
            expected_owner = self._registered_owner(repo_id)
        try:
            if owned:
                registry = self._registry if self._registry is not None else RepositoryRegistry()
                dispatcher = EnhancedDispatcher(
                    enable_advanced_features=False,
                    use_plugin_factory=True,
                    semantic_search_enabled=get_settings().semantic_search_enabled,
                    memory_aware=False,
                    multi_repo_enabled=False,
                )
                manager = GitAwareIndexManager(registry, dispatcher)
            info = manager.registry.get(repo_id)
            if info is None or (
                repo_path is not None and Path(info.path).resolve() != Path(repo_path).resolve()
            ):
                raise ValueError("Artifact destination is not the registered repository")
            result = manager.restore_verified_artifact(
                repo_id, extracted, expected_commit=commit, expected_owner=expected_owner
            )
            if result.action != "full_index":
                raise ValueError(result.error or "Artifact generation was not admitted")
            current = manager.registry.get(repo_id)
            published = result.readiness
            if current is None or (
                current.registration_id != expected_owner.registration_id
                or current.index_generation != published["index_generation"]
                or str(current.index_path) != published["index_path"]
            ):
                raise ArtifactSuperseded("Artifact generation was superseded after publication")
            return [published["index_path"]]
        finally:
            if owned:
                try:
                    if dispatcher is not None:
                        dispatcher.shutdown()
                finally:
                    if manager is not None and manager.store_registry is not None:
                        manager.store_registry.shutdown()

    def download_latest(
        self,
        *,
        output_dir: Path,
        backup: bool = True,
        full_only: bool = True,
        **kwargs: Any,
    ) -> ArtifactDownloadResult:
        if kwargs.get("repo_id") is not None and kwargs.get("expected_owner") is None:
            kwargs["expected_owner"] = self._registered_owner(kwargs["repo_id"])
        artifacts = self.list_artifacts()
        if full_only:
            artifacts = [a for a in artifacts if not re.search(r"-delta(?:-|$)", a.get("name", ""))]
        best = self.find_best_artifact(artifacts)
        if not best:
            raise RuntimeError("No compatible artifacts found")
        targeted = any(kwargs.get(key) for key in ("repo_id", "tracked_branch", "target_commit"))
        if not targeted or kwargs.get("allow_unsafe"):
            return self.download_selected_artifact(
                best, output_dir=output_dir, backup=backup, **kwargs
            )
        candidates = [best, *[artifact for artifact in artifacts if artifact is not best]]
        commit = kwargs.get("target_commit")
        if commit:
            # Newest first, so that an unusable older archive cannot hide a newer one.
            # Discovery hints affect priority only; authenticated metadata still gates install.
            candidates = sorted(
                artifacts,
                key=lambda artifact: not (
                    artifact.get("workflow_run", {}).get("head_sha") == commit
                    or commit in artifact.get("name", "")
                ),
            )
        return self._install_first_usable(
            candidates, output_dir=output_dir, backup=backup, **kwargs
        )

    def _install_first_usable(
        self, candidates: List[Dict[str, Any]], **kwargs: Any
    ) -> ArtifactDownloadResult:
        """Install the first candidate that passes every check; no check is relaxed.

        A candidate that cannot be used never ends the search, or it would hide a good one.
        If none is usable, the reason why the first one of the requested target was refused
        is reported.
        """
        failure: Optional[Exception] = None
        outage: Optional[ArtifactDownloadResult] = None
        deadline = time.monotonic() + CANDIDATE_SEARCH_SECONDS
        for candidate in candidates[:MAX_IDENTITY_CANDIDATES]:
            if time.monotonic() > deadline:
                logger.warning("Stopped looking for a usable index archive: time limit reached")
                break
            try:
                result = self.download_selected_artifact(candidate, **kwargs)
            except ArtifactIdentityMismatch:
                continue
            except ArtifactSuperseded:
                raise  # A newer index is in service; an older archive must not replace it.
            except Exception as exc:
                failure = failure or exc
                reason = f"{type(exc).__name__}: {exc}"
            else:
                if getattr(result, "installed_items", None) != []:
                    return result
                outage = outage or result
                reason = "the download failed"
            for unpacked in Path(kwargs["output_dir"]).glob("verified-*"):
                shutil.rmtree(unpacked, ignore_errors=True)  # Each can take up to 2 GiB.
            print(f"⚠️  Archive {candidate.get('name')} was not used: {reason}")
            logger.info("Index archive %s was not used: %s", candidate.get("name"), reason)
        if failure is not None:
            raise failure
        if outage is not None:
            return outage
        raise ArtifactIdentityMismatch(
            "No authenticated artifact matched the requested identity (repository, branch and "
            "commit) within the candidate limit. An archive from another clone must be for the "
            "commit that is checked out here; if an older version published it, publish it again. "
            "To build the index here instead, run `mcp-index repository sync`"
        )

    def recover(
        self,
        *,
        branch: Optional[str],
        commit: Optional[str],
        output_dir: Path,
        backup: bool = True,
        **kwargs: Any,
    ) -> ArtifactDownloadResult:
        if kwargs.get("repo_id") is not None and kwargs.get("expected_owner") is None:
            kwargs["expected_owner"] = self._registered_owner(kwargs["repo_id"])
        artifacts = self.list_artifacts()
        candidates = self._recovery_candidates(artifacts, branch=branch, commit=commit)
        if not candidates:
            details = []
            if branch:
                details.append(f"branch={branch}")
            if commit:
                details.append(f"commit={commit}")
            raise RuntimeError(
                "No matching artifact found for recovery criteria"
                + (f" ({', '.join(details)})" if details else "")
            )
        print(f"\n✅ Recovery artifact selected: {candidates[0]['name']}")
        if len(candidates) == 1 or kwargs.get("allow_unsafe"):
            return self.download_selected_artifact(
                candidates[0], output_dir=output_dir, backup=backup, **kwargs
            )
        return self._install_first_usable(
            candidates, output_dir=output_dir, backup=backup, **kwargs
        )


def format_artifact_table(artifacts: List[Dict[str, Any]]) -> None:
    if not artifacts:
        print("No artifacts found.")
        return
    print("\n📦 Available Index Artifacts:")
    print("=" * 80)
    print(f"{'Name':<40} {'Size':>10} {'Created':<20} {'Promoted'}")
    print("-" * 80)
    for artifact in artifacts[:10]:
        name = artifact["name"]
        if len(name) > 40:
            name = name[:37] + "..."
        size_mb = artifact["size_in_bytes"] / 1024 / 1024
        created = datetime.fromisoformat(artifact["created_at"].replace("Z", "+00:00"))
        created_str = created.strftime("%Y-%m-%d %H:%M")
        promoted = "✓" if "-promoted" in artifact["name"] else ""
        print(f"{name:<40} {size_mb:>8.1f}MB {created_str:<20} {promoted}")
    if len(artifacts) > 10:
        print(f"\n... and {len(artifacts) - 10} more artifacts")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download index files from GitHub Actions Artifacts"
    )
    subparsers = parser.add_subparsers(dest="command", help="Commands")

    list_parser = subparsers.add_parser("list", help="List available artifacts")
    list_parser.add_argument("--filter", help="Filter artifact names")

    download_parser = subparsers.add_parser("download", help="Download and install indexes")
    download_parser.add_argument("--artifact-id", type=int, help="Specific artifact ID to download")
    download_parser.add_argument(
        "--latest", action="store_true", help="Download latest compatible artifact"
    )
    download_parser.add_argument(
        "--full-only",
        action="store_true",
        help="Only allow full artifacts (skip delta artifacts)",
    )
    download_parser.add_argument(
        "--no-backup", action="store_true", help="Skip backup of existing indexes"
    )
    download_parser.add_argument("--output-dir", default=".", help="Output directory")

    info_parser = subparsers.add_parser("info", help="Show artifact information")
    info_parser.add_argument("artifact_id", type=int, help="Artifact ID")

    recover_parser = subparsers.add_parser(
        "recover", help="Recover index from artifact matching branch/commit"
    )
    recover_parser.add_argument("--branch", help="Target branch name")
    recover_parser.add_argument("--commit", help="Target commit SHA")
    recover_parser.add_argument(
        "--no-backup", action="store_true", help="Skip backup of existing indexes"
    )
    recover_parser.add_argument("--output-dir", default=".", help="Output directory")

    parser.add_argument("--repo", help="GitHub repository (owner/name)")
    return parser


def run_cli(args: argparse.Namespace) -> int:
    downloader = IndexArtifactDownloader(repo=args.repo)
    if args.command == "list":
        artifacts = downloader.list_artifacts(name_filter=args.filter)
        format_artifact_table(artifacts)
        if artifacts:
            print(f"\nTotal: {len(artifacts)} artifacts")
        return 0

    if args.command == "download":
        output_dir = Path(args.output_dir) / "artifact_download"
        output_dir.mkdir(exist_ok=True)
        try:
            if args.artifact_id:
                artifact = next(
                    (
                        item
                        for item in downloader.list_artifacts()
                        if item["id"] == args.artifact_id
                    ),
                    {"id": args.artifact_id, "name": str(args.artifact_id)},
                )
                downloader.download_selected_artifact(
                    artifact, output_dir=output_dir, backup=not args.no_backup
                )
            elif args.latest:
                downloader.download_latest(
                    output_dir=output_dir,
                    backup=not args.no_backup,
                    full_only=args.full_only,
                )
            else:
                print("❌ Specify --artifact-id or --latest")
                return 1
        finally:
            shutil.rmtree(output_dir, ignore_errors=True)
        return 0

    if args.command == "info":
        artifacts = downloader.list_artifacts()
        artifact = next((item for item in artifacts if item["id"] == args.artifact_id), {})
        if not artifact:
            print(f"❌ Artifact {args.artifact_id} not found")
            return 1
        print("\n📋 Artifact Information:")
        print(f"   Name: {artifact['name']}")
        print(f"   ID: {artifact['id']}")
        print(f"   Size: {artifact['size_in_bytes'] / 1024 / 1024:.1f} MB")
        print(f"   Created: {artifact['created_at']}")
        print(f"   Expires: {artifact['expires_at']}")
        return 0

    if args.command == "recover":
        if not args.branch and not args.commit:
            print("❌ Specify at least one of --branch or --commit")
            return 1
        output_dir = Path(args.output_dir) / "artifact_recovery"
        output_dir.mkdir(exist_ok=True)
        try:
            downloader.recover(
                branch=args.branch,
                commit=args.commit,
                output_dir=output_dir,
                backup=not args.no_backup,
            )
        finally:
            shutil.rmtree(output_dir, ignore_errors=True)
        return 0

    print(build_parser().format_help())
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 1
    try:
        return run_cli(args)
    except Exception as exc:
        print(f"\n❌ Error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
