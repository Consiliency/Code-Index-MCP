"""Prepare and publish index artifacts for GitHub Actions."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, NamedTuple, Optional, Tuple
from urllib.parse import quote, urlsplit

from mcp_server.artifacts.attestation import (
    Attestation,
    AttestationError,
    _attestation_mode,
    attest,
    verify_attestation,
)
from mcp_server.config.settings import get_settings
from mcp_server.core.errors import record_handled_error
from mcp_server.core.parse_failures import shown_names

from .manifest_v2 import (
    ArtifactManifestV2,
    ManifestUnit,
    build_logical_artifact_id,
    build_semantic_profile_hash,
)
from .secure_export import SecureIndexExporter
from .semantic_profiles import (
    extract_semantic_profile_metadata,
    get_primary_semantic_profile_metadata,
)

logger = logging.getLogger(__name__)


def _metadata_bytes(metadata: Dict[str, Any]) -> bytes:
    """Keep prepared and uploaded attestation subjects byte-identical."""
    return (json.dumps(metadata, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


class IndexArtifactUploader:
    """Handle uploading index files to GitHub Actions Artifacts."""

    def __init__(
        self,
        repo: Optional[str] = None,
        token: Optional[str] = None,
        *,
        repo_path: Path | str | None = None,
    ):
        self.repo = repo or (
            self._detect_repository(repo_path)
            if repo_path is not None
            else self._detect_repository()
        )
        self.token = token or os.environ.get("GITHUB_TOKEN", "")
        self._source_path = repo_path
        self.index_files = [
            "current.db",
            "vector_index.qdrant",
            ".index_metadata.json",
        ]

    def _detect_repository(self, repo_path: Path | str | None = None) -> str:
        try:
            result = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                check=True,
                cwd=repo_path,
                timeout=10,
            )
            url = result.stdout.strip()
            if url.startswith("git@"):
                url = "ssh://" + url.replace(":", "/", 1)
            parsed = urlsplit(url)
            parts = parsed.path.strip("/").removesuffix(".git").split("/")
            if (
                parsed.hostname != "github.com"
                or parsed.query
                or parsed.fragment
                or len(parts) != 2
                or any(
                    part in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", part)
                    for part in parts
                )
            ):
                raise ValueError("Origin is not a supported GitHub repository")
            return "/".join(parts)
        except Exception as exc:
            raise RuntimeError(
                "Failed to detect repository. Pass --repo owner/name or run inside a "
                f"git clone with origin configured ({type(exc).__name__})"
            ) from exc

    def _source_repository(self) -> Optional[str]:
        """Return ``owner/name`` in lower case when this checkout is the repository published to.

        Repository IDs are hashes of a local path, so they mean nothing to another
        clone. The origin URL itself can hold credentials and is never recorded.
        """
        try:
            source = self._detect_repository(self._source_path)
        except RuntimeError:
            source = ""
        if source.casefold() == self.repo.casefold():
            return source.lower()
        logger.warning(
            "The origin of this checkout is not github.com/%s, so registered clones elsewhere "
            "cannot use this artifact.",
            self.repo,
        )
        return None

    def compress_indexes(
        self,
        output_path: Path = Path("index-archive.tar.gz"),
        secure: bool = True,
        *,
        repo_path: Path | str = ".",
        index_location: Path | str | None = None,
        index_path: Path | str | None = None,
        semantic_indexer=None,
    ) -> Tuple[Path, str, int]:
        repo_root = Path(repo_path)
        self._source_path = repo_root
        index_root = (
            Path(index_location) if index_location is not None else repo_root / ".mcp-index"
        )
        db_path = Path(index_path) if index_path is not None else index_root / "current.db"
        self._refuse_degraded_generation(db_path)
        self._refuse_missing_vectors(db_path)
        exporter = SecureIndexExporter(
            repo_path=repo_root,
            index_location=index_root,
            index_path=db_path,
            semantic_indexer=semantic_indexer,
            secure=secure,
        )
        stats = exporter.create_secure_archive(str(output_path))
        checksum = self._calculate_checksum(output_path)
        size = output_path.stat().st_size
        self._prepared_archive_identity = (
            checksum,
            size,
            stats["schema_version"],
            stats["chunk_identity_algorithm"],
        )
        print(f"Archive created: {output_path} ({size} bytes)")
        print(f"Files included: {stats['files_included']}; excluded: {stats['files_excluded']}")
        return output_path, checksum, size

    @staticmethod
    def _refuse_degraded_generation(db_path: Path) -> None:
        """Never publish a generation that left languages out (#117), has files its
        plugin could not parse (#208) or has old symbol names (#218).

        Another host would hydrate it as complete coverage, and binaries
        older than #117 ignore the marker.
        """
        from mcp_server.storage.sqlite_store import read_coverage_marker

        if not db_path.is_file():
            return
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            marker = read_coverage_marker(conn)
        if marker:
            languages = ", ".join(sorted(marker.get("languages") or {}))
            if marker.get("files") and not languages:
                files = shown_names(entry["path"] for entry in marker["files"])
                raise ValueError(
                    f"Index coverage is degraded (files that could not be parsed: {files}); "
                    "change or exclude them and reindex before publishing an artifact"
                )
            if marker.get("old_names") and not languages:
                raise ValueError(
                    "Index coverage is degraded (an older version may have stored wrong or "
                    f"incomplete symbols for {len(marker['old_names'])} Rust, Swift, Kotlin, C#, Java, Dart or C/C++ file(s)); "
                    "`mcp-index repository status` says what to do before publishing an artifact"
                )
            languages = languages or "unknown"
            from mcp_server.plugins.plugin_factory import PluginFactory

            missing = {name for entry in marker["languages"].values() for name in entry["grammars"]}
            raise ValueError(
                "Index coverage is degraded (left out because their tree-sitter grammars or "
                f"extras were unavailable: {languages}). {PluginFactory.missing_advice(missing)} "
                "Then reindex before publishing an artifact"
            )

    @staticmethod
    def _refuse_missing_vectors(db_path: Path) -> None:
        """Never publish an index whose semantic work is unfinished.

        The archive does not carry the marker, so another host could neither
        explain nor repair the gap. With semantic search off, the exporter
        shares the complete text and leaves all vectors out.
        """
        if not get_settings().semantic_search_enabled:
            return
        marker = IndexArtifactUploader._semantic_incomplete(db_path)
        if marker:
            raise ValueError(
                "Semantic search is not ready for this index "
                f"({marker['stage']}: {marker['error']}); fix the cause and run "
                "`mcp-index repository sync` before publishing an artifact, or set "
                "SEMANTIC_SEARCH_ENABLED=false to share a text-only index"
            )

    @staticmethod
    def _semantic_incomplete(db_path: Path) -> Optional[Dict[str, Any]]:
        from mcp_server.storage.sqlite_store import read_semantic_incomplete

        if not db_path.is_file():
            return None
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return read_semantic_incomplete(conn)

    def _calculate_checksum(self, file_path: Path) -> str:
        sha256 = hashlib.sha256()
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(8192), b""):
                sha256.update(chunk)
        return sha256.hexdigest()

    def create_metadata(
        self,
        checksum: str,
        size: int,
        secure: bool = True,
        artifact_type: str = "full",
        delta_from: Optional[str] = None,
        *,
        attestation: Optional[Attestation] = None,
        repo_id: Optional[str] = None,
        tracked_branch: Optional[str] = None,
        commit: Optional[str] = None,
        index_generation: Optional[str] = None,
        schema_version: Optional[str] = None,
        semantic_profile_hash: Optional[str] = None,
        index_location: Path | str | None = None,
        index_path: Path | str | None = None,
    ) -> Dict[str, Any]:
        if commit is None or tracked_branch is None:
            try:
                detected_commit = subprocess.run(
                    ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
                ).stdout.strip()
                detected_branch = subprocess.run(
                    ["git", "branch", "--show-current"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                commit = commit or detected_commit
                tracked_branch = tracked_branch or detected_branch
            except Exception as exc:
                record_handled_error(__name__, exc)
                commit = commit or "unknown"
                tracked_branch = tracked_branch or "unknown"

        prepared_identity = getattr(self, "_prepared_archive_identity", None)
        if prepared_identity and prepared_identity[:2] != (checksum, size):
            raise ValueError("Metadata does not match the prepared archive")
        if prepared_identity and prepared_identity[:2] == (checksum, size):
            _, _, exported_schema, chunk_identity_algorithm = prepared_identity
            if schema_version is not None and str(schema_version) != exported_schema:
                raise ValueError("Requested schema version disagrees with exported index")
            schema_version = exported_schema
        else:
            chunk_identity_algorithm = self._get_chunk_identity_algorithm(index_path)
            actual_schema = self._get_schema_version(index_path=index_path)
            if index_path is not None:
                from mcp_server.storage.sqlite_store import SQLiteStore

                if not actual_schema.isdigit() or int(actual_schema) > SQLiteStore.SCHEMA_VERSION:
                    raise ValueError("Index has an unsupported SQLite schema")
                if schema_version is not None and str(schema_version) != actual_schema:
                    raise ValueError("Requested schema version disagrees with index")
            schema_version = (
                actual_schema if index_path is not None else schema_version or actual_schema
            )
        compatibility = self._build_compatibility_metadata(
            schema_version, index_location=index_location, index_path=index_path
        )
        semantic_profiles = compatibility.get("semantic_profiles")
        semantic_profile_hash = semantic_profile_hash or build_semantic_profile_hash(
            semantic_profiles if isinstance(semantic_profiles, dict) else None
        )
        repo_id = repo_id or self.repo
        logical_artifact_id = build_logical_artifact_id(
            repo_id,
            tracked_branch or "unknown",
            commit or "unknown",
            semantic_profile_hash,
            artifact_type,
        )
        manifest = ArtifactManifestV2(
            logical_artifact_id=logical_artifact_id,
            repo_id=repo_id,
            branch=tracked_branch or "unknown",
            tracked_branch=tracked_branch or "unknown",
            commit=commit or "unknown",
            schema_version=schema_version,
            semantic_profile_hash=semantic_profile_hash,
            checksum=checksum,
            artifact_type=artifact_type,
            chunk_schema_version=str(compatibility.get("chunk_schema_version", schema_version)),
            chunk_identity_algorithm=chunk_identity_algorithm,
            units=[
                ManifestUnit(
                    unit_type="lexical",
                    unit_id=f"lexical-{(commit or 'unknown')[:8]}",
                    checksum=checksum,
                    size_bytes=size,
                )
            ],
        )
        meta: Dict[str, Any] = {
            "version": "1.0",
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "repo_id": repo_id,
            "commit": commit,
            "index_generation": index_generation,
            "tracked_branch": tracked_branch,
            "branch": tracked_branch,
            "schema_version": schema_version,
            "semantic_profile_hash": semantic_profile_hash,
            "logical_artifact_id": logical_artifact_id,
            "artifact_type": artifact_type,
            "base_commit": delta_from,
            "target_commit": commit,
            "checksum": checksum,
            "compressed_size": size,
            "index_stats": self._get_index_stats(
                index_path=index_path, index_location=index_location
            ),
            "compatibility": compatibility,
            "security": {
                "filtered": secure,
                "filter_type": "gitignore + mcp-index-ignore" if secure else "none",
                "export_method": "secure" if secure else "unsafe",
            },
            "manifest_v2": manifest.to_dict(),
        }
        source_repository = self._source_repository()
        if source_repository:
            meta["source_repository"] = source_repository
        if attestation is not None:
            meta["attestation_url"] = attestation.bundle_url
        return meta

    def _read_index_metadata(self, index_location: Path | str | None = None) -> Dict[str, Any]:
        metadata_path = (
            Path(index_location) / ".index_metadata.json"
            if index_location is not None
            else Path(".index_metadata.json")
        )
        if not metadata_path.exists():
            return {}
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        except Exception as exc:
            record_handled_error(__name__, exc)
            return {}
        return payload if isinstance(payload, dict) else {}

    def _build_compatibility_metadata(
        self,
        schema_version: str,
        index_location: Path | str | None = None,
        *,
        index_path: Path | str | None = None,
    ) -> Dict[str, Any]:
        index_metadata = (
            SecureIndexExporter.read_generation_metadata(
                Path(index_path), Path(index_location or Path(index_path).parent)
            )
            if index_path is not None
            else self._read_index_metadata(index_location=index_location)
        )
        if index_path is not None and self._semantic_incomplete(Path(index_path)):
            # The exporter left all vectors out. Naming their model would turn
            # away receivers with another model, who can use the text.
            return {
                "schema_version": schema_version,
                "chunk_schema_version": str(
                    index_metadata.get("chunk_schema_version") or schema_version
                ),
                "embedding_model": None,
            }
        profile_id, primary_profile = get_primary_semantic_profile_metadata(index_metadata)
        semantic_profiles = extract_semantic_profile_metadata(index_metadata)
        semantic_profiles = {
            name: {key: value for key, value in profile.items() if key != "qdrant_path"}
            for name, profile in semantic_profiles.items()
        }
        settings = get_settings()

        primary_profile = primary_profile or {}
        compatibility: Dict[str, Any] = {
            "schema_version": schema_version,
            "chunk_schema_version": str(
                index_metadata.get("chunk_schema_version") or schema_version
            ),
            "embedding_model": primary_profile.get("embedding_model")
            or index_metadata.get("embedding_model")
            or settings.semantic_embedding_model,
            "embedding_dimension": primary_profile.get("model_dimension")
            or index_metadata.get("model_dimension")
            or 1024,
            "distance_metric": primary_profile.get("distance_metric")
            or index_metadata.get("distance_metric")
            or "cosine",
        }

        if profile_id:
            compatibility["semantic_profile"] = profile_id

        if semantic_profiles:
            compatibility["semantic_profiles"] = semantic_profiles
            compatibility["available_semantic_profiles"] = sorted(semantic_profiles)
            embedding_models = sorted(
                {
                    str(profile.get("embedding_model"))
                    for profile in semantic_profiles.values()
                    if profile.get("embedding_model")
                }
            )
            if embedding_models:
                compatibility["embedding_models"] = embedding_models

        return compatibility

    def _get_schema_version(self, index_path: Path | str | None = None) -> str:
        db_path = Path(index_path) if index_path is not None else Path("code_index.db")
        if not db_path.exists():
            return os.environ.get("INDEX_SCHEMA_VERSION", "2")
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                cursor = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
                )
                if cursor.fetchone() is None:
                    return os.environ.get("INDEX_SCHEMA_VERSION", "2")
                value = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
                return (
                    str(value) if value is not None else os.environ.get("INDEX_SCHEMA_VERSION", "2")
                )
            finally:
                conn.close()
        except Exception as exc:
            record_handled_error(__name__, exc)
            return os.environ.get("INDEX_SCHEMA_VERSION", "2")

    def _get_chunk_identity_algorithm(self, index_path: Path | str | None) -> str:
        from mcp_server.storage.sqlite_store import (
            LEGACY_CHUNK_ID_SCHEME,
            evaluate_chunk_scheme,
        )

        if index_path is None:
            return LEGACY_CHUNK_ID_SCHEME
        with closing(
            sqlite3.connect(Path(index_path).resolve().as_uri() + "?mode=ro", uri=True)
        ) as conn:
            status, marker, target = evaluate_chunk_scheme(conn)
        if status not in {"compatible", "compatible_legacy", "empty"}:
            raise ValueError("Index has an incompatible chunk identity scheme")
        return marker or target

    def _get_index_stats(
        self,
        *,
        index_path: Path | str | None = None,
        index_location: Path | str | None = None,
    ) -> Dict[str, Any]:
        stats: Dict[str, Any] = {}
        db_path = Path(index_path) if index_path is not None else Path(".mcp-index/current.db")
        if not db_path.exists() and index_path is None:
            db_path = Path("code_index.db")
        if db_path.exists():
            size = db_path.stat().st_size
            stats["sqlite"] = {
                "size_bytes": size,
                "size_mb": round(size / 1024 / 1024, 1),
            }
            try:
                conn = sqlite3.connect(str(db_path))
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM files")
                stats["sqlite"]["files"] = cursor.fetchone()[0]
                cursor.execute("SELECT COUNT(*) FROM symbols")
                stats["sqlite"]["symbols"] = cursor.fetchone()[0]
                conn.close()
            except Exception as exc:
                record_handled_error(__name__, exc)
                pass
        vector_path = (
            Path(index_location) / "vector_index.qdrant"
            if index_location is not None
            else Path(".mcp-index/vector_index.qdrant")
        )
        if not vector_path.exists() and index_location is None and index_path is None:
            vector_path = Path("vector_index.qdrant")
        if vector_path.exists():
            total_size = sum(
                item.stat().st_size for item in vector_path.rglob("*") if item.is_file()
            )
            stats["vector"] = {
                "size_bytes": total_size,
                "size_mb": round(total_size / 1024 / 1024, 1),
            }
        return stats

    def write_metadata_file(
        self,
        *,
        checksum: str,
        size: int,
        output_path: Path | str = "artifact-metadata.json",
        secure: bool = True,
        artifact_type: str = "full",
        delta_from: Optional[str] = None,
        repo_id: Optional[str] = None,
        tracked_branch: Optional[str] = None,
        commit: Optional[str] = None,
        index_generation: Optional[str] = None,
        schema_version: Optional[str] = None,
        semantic_profile_hash: Optional[str] = None,
        index_location: Path | str | None = None,
        index_path: Path | str | None = None,
        attestation: Optional[Attestation] = None,
    ) -> Path:
        metadata = self.create_metadata(
            checksum,
            size,
            secure=secure,
            artifact_type=artifact_type,
            delta_from=delta_from,
            attestation=attestation,
            repo_id=repo_id,
            tracked_branch=tracked_branch,
            commit=commit,
            index_generation=index_generation,
            schema_version=schema_version,
            semantic_profile_hash=semantic_profile_hash,
            index_location=index_location,
            index_path=index_path,
        )
        destination = Path(output_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as handle:
            handle.write(_metadata_bytes(metadata))
        return destination

    def trigger_workflow(self, archive_path: Path, metadata: Dict[str, Any]) -> None:
        # GitHub workflow_dispatch cannot upload local files; use release upload instead
        self.upload_direct(archive_path, metadata)

    def _ensure_gh_cli(self) -> None:
        # Verify gh CLI is available
        try:
            self._run_gh(["gh", "--version"], deadline=time.monotonic() + 5)
        except (FileNotFoundError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(
                "gh CLI is required for artifact upload. " "Install from https://cli.github.com"
            ) from exc

    @staticmethod
    def _run_gh(command: list[str], *, deadline: float) -> str:
        """Bound CLI metadata and mutation responses without automatic retries."""
        from .artifact_download import _download_bounded

        output = io.BytesIO()
        _download_bounded(command, output, 1024**2, deadline)
        return output.getvalue().decode("utf-8")

    def _build_release_asset_bundle(
        self,
        archive_path: Path,
        metadata: Dict[str, Any],
        *,
        attestation: Optional[Attestation] = None,
        bundle_dir: Path | None = None,
    ) -> "ReleaseAssetBundle":
        checksum = str(metadata.get("checksum") or "").strip()
        if not checksum:
            raise ValueError("artifact metadata checksum is required for direct upload")

        if bundle_dir is None:
            bundle_dir = Path(
                tempfile.mkdtemp(prefix=".mcp-artifact-release-", dir=archive_path.parent)
            )
        bundle_dir.mkdir(parents=True, exist_ok=True)

        published_archive = bundle_dir / "index-archive.tar.gz"
        with archive_path.open("rb") as source, published_archive.open("xb") as target:
            shutil.copyfileobj(source, target)
        if self._calculate_checksum(published_archive) != checksum:
            raise ValueError("Prepared archive changed while constructing the release bundle")
        archive_path = published_archive

        metadata_path = bundle_dir / "artifact-metadata.json"
        with metadata_path.open("xb") as handle:
            handle.write(_metadata_bytes(metadata))

        checksum_path = bundle_dir / f"{archive_path.name}.sha256"
        checksum_path.write_text(f"{checksum}  {archive_path.name}\n", encoding="utf-8")

        attestation_path: Optional[Path] = None
        if attestation is not None and attestation.bundle_path and attestation.bundle_path.exists():
            attestation_path = bundle_dir / "artifact-metadata.json.attestation.jsonl"
            with attestation_path.open("xb") as handle:
                handle.write(attestation.bundle_path.read_bytes())

        assets = [archive_path, metadata_path, checksum_path]
        if attestation_path is not None:
            assets.append(attestation_path)

        return ReleaseAssetBundle(
            archive_path=archive_path,
            metadata_path=metadata_path,
            checksum_path=checksum_path,
            attestation_path=attestation_path,
            asset_paths=tuple(assets),
        )

    def _release_matches(self, tag: str, *, deadline: float) -> list[Dict[str, Any]]:
        # GitHub's by-tag endpoint only returns published releases.
        result = self._run_gh(
            [
                "gh",
                "api",
                f"/repos/{self.repo}/releases?per_page=100",
                "--paginate",
                "--jq",
                ".[] | select(.tag_name == "
                + json.dumps(tag)
                + ") | {tag_name, draft, assets: [.assets[] | {name, digest, state}]}",
            ],
            deadline=deadline,
        )
        releases = [json.loads(line) for line in result.splitlines() if line.strip()]
        if any(not isinstance(item, dict) for item in releases):
            raise RuntimeError("Artifact release listing is malformed")
        return [item for item in releases if isinstance(item, dict) and item.get("tag_name") == tag]

    def _verify_release_assets(
        self, tag: str, expected_assets: Dict[str, str], *, deadline: float, draft: bool = False
    ) -> None:
        if draft:
            matches = self._release_matches(tag, deadline=deadline)
            if len(matches) != 1:
                raise RuntimeError("Artifact draft release is missing or ambiguous")
            payload = matches[0]
        else:
            try:
                result = self._run_gh(
                    ["gh", "api", f"/repos/{self.repo}/releases/tags/{quote(tag, safe='')}"],
                    deadline=deadline,
                )
            except subprocess.CalledProcessError as exc:
                raise RuntimeError("Published artifact release is unavailable") from exc
            payload = json.loads(result or "{}")
        if payload.get("tag_name") != tag or payload.get("draft") is not draft:
            raise RuntimeError("Artifact release identity or publication state does not match")
        assets = payload.get("assets")
        if not isinstance(assets, list) or any(not isinstance(item, dict) for item in assets):
            raise RuntimeError(f"Release {tag} returned malformed asset payload")
        actual = {item.get("name"): item.get("digest") for item in assets}
        expected = {name: f"sha256:{digest}" for name, digest in expected_assets.items()}
        if (
            len(actual) != len(assets)
            or actual != expected
            or any(item.get("state") != "uploaded" for item in assets)
        ):
            raise RuntimeError("Artifact release assets do not match the exact prepared bytes")

    def upload_prepared(
        self,
        archive_path: Path,
        metadata_path: Path,
        *,
        repo_id: Optional[str] = None,
        tracked_branch: Optional[str] = None,
        commit: Optional[str] = None,
        index_generation: Optional[str] = None,
    ) -> None:
        """Verify and upload existing signed bytes without rebuilding metadata."""
        from .artifact_download import IndexArtifactDownloader

        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict) or metadata.get("checksum") != self._calculate_checksum(
            archive_path
        ):
            raise ValueError("Prepared archive checksum does not match its metadata")
        if metadata_path.read_bytes() != _metadata_bytes(metadata):
            raise ValueError("Prepared metadata is not canonical; prepare and sign again")
        reasons = IndexArtifactDownloader(repo=self.repo).validate_artifact_identity(
            metadata, repo_id=repo_id, tracked_branch=tracked_branch, target_commit=commit
        )
        if reasons:
            raise ValueError("Prepared artifact identity mismatch: " + "; ".join(reasons))
        if index_generation is not None and metadata.get("index_generation") != index_generation:
            raise ValueError("Prepared artifact identity mismatch: index generation differs")
        if "manifest_v2" in metadata or "artifact_manifest_v2" in metadata:
            from .integrity_gate import validate_artifact_integrity

            integrity = validate_artifact_integrity(metadata, archive_path)
            if not integrity.passed:
                raise ValueError(
                    "Prepared artifact integrity validation failed: " + "; ".join(integrity.reasons)
                )
        attestation = attest(metadata_path, repo=self.repo)
        self.upload_direct(archive_path, metadata, attestation=attestation)

    def upload_direct(
        self,
        archive_path: Path,
        metadata: Dict[str, Any],
        *,
        release_tag: Optional[str] = None,
        attestation: Optional[Attestation] = None,
    ) -> None:
        if metadata.get("checksum") != self._calculate_checksum(archive_path):
            raise ValueError("Prepared archive checksum does not match its metadata")
        if "manifest_v2" in metadata or "artifact_manifest_v2" in metadata:
            from .integrity_gate import validate_artifact_integrity

            integrity = validate_artifact_integrity(metadata, archive_path)
            if not integrity.passed:
                raise ValueError(
                    "Prepared artifact integrity validation failed: " + "; ".join(integrity.reasons)
                )
        bundle = self._build_release_asset_bundle(archive_path, metadata, attestation=attestation)
        if attestation is None:
            attestation = attest(bundle.metadata_path, repo=self.repo)
        else:
            attestation = replace(attestation, bundle_path=bundle.attestation_path)
            verify_attestation(bundle.metadata_path, attestation, expected_repo=self.repo)
        self._ensure_gh_cli()

        metadata_digest = self._calculate_checksum(bundle.metadata_path)
        tag = str(
            release_tag
            or f"{metadata.get('logical_artifact_id') or 'index-artifact'}-{metadata_digest}"
        )
        expected_assets = {path.name: self._calculate_checksum(path) for path in bundle.asset_paths}
        source_commit = str(metadata.get("commit", ""))
        commit = source_commit[:8]
        target = ["--target", source_commit] if re.fullmatch(r"[0-9a-f]{40}", source_commit) else []
        deadline = time.monotonic() + 300
        existing = self._release_matches(tag, deadline=deadline)
        if len(existing) > 1:
            raise RuntimeError("Artifact release tag is ambiguous")
        if existing:
            draft = existing[0].get("draft")
            if type(draft) is not bool:
                raise RuntimeError("Artifact release publication state is malformed")
            self._verify_release_assets(tag, expected_assets, deadline=deadline, draft=draft)
            if draft:
                self._run_gh(
                    ["gh", "release", "edit", tag, "--repo", self.repo, "--draft=false"],
                    deadline=deadline,
                )
                self._verify_release_assets(tag, expected_assets, deadline=deadline)
            shutil.rmtree(bundle.archive_path.parent)
            return
        # Creating the draft acquires publication ownership. A retry may only
        # promote a complete draft with the same prepared bytes.
        try:
            self._run_gh(
                [
                    "gh",
                    "release",
                    "create",
                    tag,
                    "--repo",
                    self.repo,
                    "--draft",
                    "--title",
                    f"Index: latest ({commit})",
                    "--notes",
                    f"Auto-updated index artifact. Commit: {metadata.get('commit', 'unknown')}",
                    *target,
                ],
                deadline=deadline,
            )
        except subprocess.CalledProcessError:
            try:
                self._verify_release_assets(tag, expected_assets, deadline=deadline)
            except RuntimeError as exc:
                if str(exc) != "Published artifact release is unavailable":
                    raise
                self._verify_release_assets(tag, expected_assets, deadline=deadline, draft=True)
                self._run_gh(
                    ["gh", "release", "edit", tag, "--repo", self.repo, "--draft=false"],
                    deadline=deadline,
                )
                self._verify_release_assets(tag, expected_assets, deadline=deadline)
            shutil.rmtree(bundle.archive_path.parent)
            return

        # Never clobber another attempt, including an incomplete draft.
        self._run_gh(
            [
                "gh",
                "release",
                "upload",
                tag,
                "--repo",
                self.repo,
                *[str(asset_path) for asset_path in bundle.asset_paths],
            ],
            deadline=deadline,
        )
        self._verify_release_assets(tag, expected_assets, deadline=deadline, draft=True)
        self._run_gh(
            ["gh", "release", "edit", tag, "--repo", self.repo, "--draft=false"], deadline=deadline
        )
        self._verify_release_assets(tag, expected_assets, deadline=deadline)

        size_mb = archive_path.stat().st_size / 1024 / 1024
        print(
            f"✅ Uploaded {archive_path.name} ({size_mb:.1f} MB) to "
            f"https://github.com/{self.repo}/releases/tag/{tag}"
        )
        shutil.rmtree(bundle.archive_path.parent)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Upload index files to GitHub Actions Artifacts")
    parser.add_argument("--method", choices=["workflow", "direct"], default="workflow")
    parser.add_argument(
        "--repo", help="GitHub repository (owner/name). Auto-detected if not specified."
    )
    parser.add_argument("--output", default="index-archive.tar.gz", help="Output archive filename")
    parser.add_argument("--validate", action="store_true", help="Validate indexes before upload")
    parser.add_argument(
        "--no-secure",
        action="store_true",
        help="Disable secure export (include all files, even sensitive ones)",
    )
    parser.add_argument(
        "--metadata-only",
        action="store_true",
        help="Only materialize artifact-metadata.json using the packaged metadata contract.",
    )
    parser.add_argument("--checksum", help="Archive checksum for --metadata-only.")
    parser.add_argument("--size", type=int, help="Archive size in bytes for --metadata-only.")
    parser.add_argument(
        "--index-location",
        help="Index directory containing current.db and .index_metadata.json.",
    )
    parser.add_argument("--index-path", help="Explicit path to the SQLite index file.")
    parser.add_argument(
        "--metadata-output",
        default="artifact-metadata.json",
        help="Output path for --metadata-only.",
    )
    parser.add_argument("--tracked-branch", help="Override tracked branch in metadata.")
    parser.add_argument("--commit", help="Override commit in metadata.")
    parser.add_argument("--schema-version", help="Override schema version in metadata.")
    parser.add_argument("--artifact-type", choices=["full", "delta"], default="full")
    parser.add_argument("--delta-from", help="Base commit SHA for delta artifacts")
    preparation = parser.add_mutually_exclusive_group()
    preparation.add_argument(
        "--prepare-only",
        action="store_true",
        help="Prepare archive and metadata for manual signing without upload.",
    )
    preparation.add_argument(
        "--prepared-archive", help="Upload these already-prepared bytes without recompression."
    )
    parser.add_argument("--prepared-metadata", help="Metadata paired with --prepared-archive.")
    return parser


def run_cli(args: argparse.Namespace) -> int:
    if args.metadata_only and (
        getattr(args, "prepare_only", False) or getattr(args, "prepared_archive", None)
    ):
        raise ValueError("--metadata-only cannot be combined with archive preparation or upload")
    uploader = IndexArtifactUploader(repo=args.repo)
    if getattr(args, "prepared_archive", None):
        if not args.prepared_metadata:
            raise ValueError("--prepared-archive requires --prepared-metadata")
        uploader.upload_prepared(Path(args.prepared_archive), Path(args.prepared_metadata))
        return 0
    if getattr(args, "prepared_metadata", None):
        raise ValueError("--prepared-metadata requires --prepared-archive")
    if getattr(args, "prepare_only", False):
        destination = Path(args.metadata_output)
        if destination.exists() or destination.is_symlink():
            raise ValueError("Prepared metadata already exists; use a fresh output path")
    index_location = Path(args.index_location) if args.index_location else Path(".mcp-index")
    index_path = Path(args.index_path) if args.index_path else index_location / "current.db"

    if args.metadata_only:
        if not args.checksum or args.size is None:
            raise ValueError("--metadata-only requires --checksum and --size")
        metadata_path = uploader.write_metadata_file(
            checksum=args.checksum,
            size=args.size,
            output_path=args.metadata_output,
            secure=not args.no_secure,
            artifact_type=args.artifact_type,
            delta_from=args.delta_from,
            repo_id=args.repo,
            tracked_branch=args.tracked_branch,
            commit=args.commit,
            schema_version=args.schema_version,
            index_location=index_location,
            index_path=index_path,
        )
        print(f"✅ Wrote metadata: {metadata_path}")
        return 0

    if not getattr(args, "prepare_only", False) and _attestation_mode() == "enforce":
        raise AttestationError(
            "ATTESTATION_PREREQ: use --prepare-only, sign the metadata digest, "
            "then upload with --prepared-archive and --prepared-metadata"
        )

    if args.validate:
        print("🔍 Validating indexes...")
        with closing(sqlite3.connect(index_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("Index integrity validation failed")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("Index foreign-key validation failed")
        print("✅ Validation passed")

    if args.artifact_type != "full" or args.delta_from:
        raise ValueError("Archive preparation supports full snapshots only; omit delta options")
    secure = not args.no_secure
    archive_path, checksum, size = uploader.compress_indexes(
        Path(args.output),
        secure=secure,
        index_location=index_location,
        index_path=index_path,
    )

    metadata = uploader.create_metadata(
        checksum,
        size,
        secure=secure,
        artifact_type="full",
        delta_from=None,
        repo_id=args.repo,
        tracked_branch=args.tracked_branch,
        commit=args.commit,
        schema_version=args.schema_version,
        index_location=index_location,
        index_path=index_path,
    )
    if getattr(args, "prepare_only", False):
        destination = Path(args.metadata_output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as handle:
            handle.write(_metadata_bytes(metadata))
        print(
            json.dumps(
                {
                    "archive": str(archive_path),
                    "metadata": str(destination),
                    "sha256": uploader._calculate_checksum(destination),
                    "signature_subject": "artifact-metadata.json",
                    "archive_sha256": checksum,
                    "uploaded": False,
                }
            )
        )
        return 0
    if args.method == "workflow":
        uploader.trigger_workflow(archive_path, metadata)
    else:
        uploader.upload_direct(archive_path, metadata)
    print("\n✨ Upload complete!")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run_cli(args)
    except Exception as exc:
        print(f"\n❌ Error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())


# ---------------------------------------------------------------------------
# ArtifactMetadata — lightweight named tuple for publisher helpers (SL-4)
# ---------------------------------------------------------------------------


class ArtifactMetadata(NamedTuple):
    archive_path: Path
    checksum: str
    size: int
    commit: str
    metadata: Dict[str, Any]


class ReleaseAssetBundle(NamedTuple):
    archive_path: Path
    metadata_path: Path
    checksum_path: Path
    attestation_path: Optional[Path]
    asset_paths: tuple[Path, ...]
