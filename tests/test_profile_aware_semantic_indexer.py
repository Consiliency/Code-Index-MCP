"""Focused tests for profile-aware semantic indexer behavior."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcp_server.artifacts.semantic_profiles import SemanticProfile, SemanticProfileRegistry
from mcp_server.utils import semantic_indexer as semantic_indexer_module
from mcp_server.utils.semantic_indexer import SemanticIndexer, ensure_qdrant_collection


class _FakeEmbeddingProvider:
    def __init__(self, provider_name: str, dimension: int) -> None:
        self._provider_name = provider_name
        self._dimension = dimension

    @property
    def provider_name(self) -> str:
        return self._provider_name

    def embed(self, texts, input_type="document"):
        del input_type
        return [[0.0] * self._dimension for _ in texts]


class _FakeQdrantClient:
    def __init__(self) -> None:
        self.upserts = []
        self.collections = {}

    def upsert(self, *, collection_name, points, wait=False):
        self.upserts.append((collection_name, list(points)))
        return SimpleNamespace(status="completed")

    def scroll(self, *, collection_name, **kwargs):
        return [], None

    def delete(self, *, collection_name, points_selector, wait=False):
        return SimpleNamespace(status="completed")

    def get_collections(self):
        return SimpleNamespace(
            collections=[SimpleNamespace(name=name) for name in self.collections.keys()]
        )

    def get_collection(self, collection_name):
        size, distance = self.collections[collection_name]
        return SimpleNamespace(
            config=SimpleNamespace(
                params=SimpleNamespace(vectors=SimpleNamespace(size=size, distance=distance))
            )
        )

    def create_collection(self, *, collection_name, vectors_config):
        self.collections[collection_name] = (vectors_config.size, vectors_config.distance)

    def recreate_collection(self, *, collection_name, vectors_config):
        self.collections[collection_name] = (vectors_config.size, vectors_config.distance)


def _sample_profiles() -> dict[str, dict[str, object]]:
    return {
        "commercial-high": {
            "provider": "voyage",
            "model_name": "voyage-code-3",
            "model_version": "2025-01",
            "vector_dimension": 1024,
            "distance_metric": "cosine",
            "normalization_policy": "provider-default",
            "chunk_schema_version": "2.0",
            "chunker_version": "treesitter-v2",
            "build_metadata": {"collection_name": "semantic-commercial-high"},
        },
        "oss-high": {
            "provider": "openai_compatible",
            "model_name": "Qwen/Qwen3-Embedding-8B",
            "model_version": "vllm-local",
            "vector_dimension": 4096,
            "distance_metric": "cosine",
            "normalization_policy": "none",
            "chunk_schema_version": "2.1",
            "chunker_version": "treesitter-v3",
            "build_metadata": {"collection_name": "semantic-oss-high"},
        },
    }


def _patch_indexer_runtime(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)

    # The default PathResolver auto-detects the repository root by walking up to
    # the nearest .git, which under pytest's tmp_path lands on /tmp and prefixes
    # every repo-relative chunk id with the pytest tmp directory. Pin detection to
    # tmp_path so relative paths (and the chunk ids derived from them) are stable.
    from mcp_server.core.path_resolver import PathResolver

    monkeypatch.setattr(PathResolver, "_detect_repository_root", lambda self: Path(tmp_path))

    def _fake_init_qdrant(self, qdrant_path):
        self._qdrant_available = True
        self._connection_mode = "memory"
        return _FakeQdrantClient()

    monkeypatch.setattr(SemanticIndexer, "_init_qdrant_client", _fake_init_qdrant)
    monkeypatch.setattr(SemanticIndexer, "_ensure_collection", lambda self: None)
    monkeypatch.setattr(SemanticIndexer, "_get_git_commit_hash", lambda self: "deadbeef")

    def _fake_provider(
        provider_name: str,
        model_name: str,
        vector_dimension: int,
        api_key=None,
        base_url=None,
        api_key_env=None,
    ):
        del model_name, api_key, base_url, api_key_env
        normalized = provider_name.strip().lower()
        if normalized in {"voyage", "voyageai"}:
            return _FakeEmbeddingProvider("voyage", vector_dimension)
        return _FakeEmbeddingProvider("openai_compatible", vector_dimension)

    monkeypatch.setattr(
        semantic_indexer_module,
        "create_embedding_provider",
        _fake_provider,
    )


class _FakeSQLiteStore:
    def __init__(self, summary_text: str | None, summary_metadata=None) -> None:
        self.summary_text = summary_text
        self.summary_metadata = summary_metadata or {}
        self.semantic_points = []

    def get_chunk_summary(self, _chunk_id: str):
        if self.summary_text is None:
            return None
        return {"summary_text": self.summary_text, **self.summary_metadata}

    def upsert_semantic_point(self, **kwargs):
        self.semantic_points.append(kwargs)

    def get_semantic_point_mappings(self, profile_id, collection, chunk_ids):
        return {
            point["chunk_id"]: str(point["point_id"])
            for point in self.semantic_points
            if point["profile_id"] == profile_id
            and point["collection"] == collection
            and point["chunk_id"] in chunk_ids
        }

    def admit_semantic_point_links(self, links, expected_summaries):
        for chunk_id, expected in expected_summaries.items():
            summary = self.get_chunk_summary(chunk_id)
            actual = (
                (
                    summary["summary_text"],
                    bool(summary.get("is_authoritative")),
                    summary.get("profile_id"),
                    summary.get("prompt_fingerprint"),
                )
                if summary is not None
                else None
            )
            if actual != expected:
                return False
        for profile_id, chunk_id, point_id, collection in links:
            self.upsert_semantic_point(
                profile_id=profile_id,
                chunk_id=chunk_id,
                point_id=point_id,
                collection=collection,
            )
        return True


def _patch_chunk_file(monkeypatch, chunk_id: str = "chunk-1") -> None:
    def _fake_chunk_file(*_args, **_kwargs):
        return [
            SimpleNamespace(
                content="def alpha(x):\n    return x + 1\n",
                metadata={"symbol": "alpha", "kind": "function", "signature_text": "alpha(x)"},
                start_line=1,
                end_line=2,
                node_type="function_definition",
                chunk_id=chunk_id,
                node_id=chunk_id,
            )
        ]

    monkeypatch.setattr(semantic_indexer_module, "chunk_file", _fake_chunk_file)


def test_profile_configuration_is_selected_from_registry(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "commercial-high")

    indexer = SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        repo_identifier="https://github.com/acme/repo.git",
        branch="main",
        commit="abcdef123456",
    )

    assert indexer.embedding_provider == "openai_compatible"
    assert indexer.embedding_model == "Qwen/Qwen3-Embedding-8B"
    assert indexer.embedding_model_version == "vllm-local"
    assert indexer.embedding_dimension == 4096
    assert indexer.distance_metric == "cosine"
    assert indexer.normalization_policy == "none"
    assert indexer.chunk_schema_version == "2.1"
    assert "__oss-high__" in indexer.collection


@pytest.mark.parametrize("variable", ["SEMANTIC_EMBEDDING_BASE_URL", "VLLM_EMBEDDING_BASE_URL"])
@pytest.mark.parametrize("profile", ["fleet_local", "standalone_local"])
def test_local_deployment_profile_refuses_hosted_embeddings(
    monkeypatch, tmp_path, profile, variable
):
    """One client embeds documents and queries, so refusing to build it covers both."""
    from mcp_server.config.settings import ModelEndpointRefused, Settings
    from mcp_server.storage.git_index_manager import (
        StagedRebuildError,
        UpdateResult,
        _format_rebuild_error,
    )
    from mcp_server.utils.embedding_providers import create_embedding_provider

    repo_root = Path(__file__).resolve().parents[1]
    _patch_indexer_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        semantic_indexer_module, "create_embedding_provider", create_embedding_provider
    )
    monkeypatch.setenv("MCP_PROFILES_PATH", str(repo_root / "code-index-mcp.profiles.yaml"))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")

    def build():
        registry = SemanticProfileRegistry.from_raw(
            Settings().get_semantic_profiles_config(), "oss_high"
        )
        return SemanticIndexer(
            qdrant_path=":memory:", profile_registry=registry, semantic_profile="oss_high"
        )

    monkeypatch.setenv(variable, "https://api.openai.com/v1")
    assert str(build().embedding_client.client.base_url) == "https://api.openai.com/v1/"
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", profile)
    with pytest.raises(ModelEndpointRefused, match="^Set SEMANTIC_EMBEDDING_BASE_URL") as refused:
        build()
    assert profile in str(refused.value)
    # The refusal survives whole in the bounded error a failed sync stores.
    error = _format_rebuild_error(
        StagedRebuildError("failed"),
        UpdateResult(failed=1, errors=[f"Full index failed: {refused.value}"]),
        strip_prefixes=[],
    )
    assert str(refused.value) in error
    monkeypatch.setenv(variable, "http://ai:8001/v1")
    assert str(build().embedding_client.client.base_url) == "http://ai:8001/v1/"


def test_legacy_fallback_remains_compatible(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)

    indexer = SemanticIndexer(collection="legacy-collection", qdrant_path=":memory:")

    assert indexer.collection == "legacy-collection"
    assert indexer.embedding_model == "voyage-code-3"
    assert indexer.embedding_dimension == 1024
    assert indexer.distance_metric == "cosine"

    expected = hashlib.sha256("voyage-code-3:1024:cosine".encode("utf-8")).hexdigest()[:16]
    assert indexer._generate_compatibility_hash() == expected

    metadata = indexer._build_metadata()
    assert "semantic_profile" not in metadata
    assert "compatibility_fingerprint" not in metadata


def test_compatibility_metadata_differs_by_profile(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "commercial-high")

    commercial = SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="commercial-high",
    )
    oss = SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
    )

    commercial_metadata = commercial._build_metadata()
    oss_metadata = oss._build_metadata()

    assert commercial_metadata["compatibility_hash"] != oss_metadata["compatibility_hash"]
    assert (
        commercial_metadata["compatibility_fingerprint"]
        != oss_metadata["compatibility_fingerprint"]
    )
    assert commercial.collection == "semantic-commercial-high"
    assert oss.collection == "semantic-oss-high"


@pytest.mark.parametrize(
    ("location", "recorded"),
    [
        ("http://user:hidden-pw@qdrant.test:6333/?k=hidden-pw", "http://qdrant.test:6333/"),
        ("http://user:hidden/pw@qdrant.test:6333", "the configured address"),
        ("http://qdrant.test:6333", "http://qdrant.test:6333"),
        ("HTTP://user:hidden-pw@qdrant.test:6333", "http://qdrant.test:6333"),
        (" https://user:hidden-pw@qdrant.test:6333 ", "https://qdrant.test:6333"),
        ("grpc://user:hidden-pw@qdrant.test:6334", "grpc://qdrant.test:6334"),
        ("qdrant://hidden-pw@qdrant.test/?k=hidden", "qdrant://qdrant.test/"),
        ("/data/a#b?c@d/vectors", "/data/a#b?c@d/vectors"),
        (":memory:", ":memory:"),
    ],
)
def test_metadata_records_where_the_vector_store_is(monkeypatch, tmp_path, location, recorded):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "commercial-high")
    metadata_file = tmp_path / ".index_metadata.json"
    # An older file holds the full address, also for a profile that is not written now.
    older = {"profile_id": "oss-high", "qdrant_path": location, "collection_name": "kept"}
    metadata_file.write_text(
        json.dumps({"qdrant_path": location, "semantic_profiles": {"oss-high": older}})
    )

    indexer = SemanticIndexer(
        collection="code-index",
        qdrant_path=location,
        profile_registry=registry,
        semantic_profile="commercial-high",
    )
    indexer._update_metadata()

    metadata = json.loads(metadata_file.read_text())
    assert indexer.qdrant_path == location
    assert metadata["qdrant_path"] == recorded
    assert metadata["semantic_profiles"]["commercial-high"]["qdrant_path"] == recorded
    assert metadata["semantic_profiles"]["oss-high"] == older | {"qdrant_path": recorded}
    assert "hidden" not in metadata_file.read_text()


def test_metadata_file_accumulates_multiple_semantic_profiles(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "commercial-high")

    SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="commercial-high",
    )
    SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
    )

    metadata = json.loads((tmp_path / ".index_metadata.json").read_text(encoding="utf-8"))

    assert metadata["semantic_profile"] == "oss-high"
    assert sorted(metadata["semantic_profiles"].keys()) == [
        "commercial-high",
        "oss-high",
    ]
    assert (
        metadata["semantic_profiles"]["commercial-high"]["compatibility_fingerprint"]
        == registry.get("commercial-high").compatibility_fingerprint
    )
    assert (
        metadata["semantic_profiles"]["oss-high"]["compatibility_fingerprint"]
        == registry.get("oss-high").compatibility_fingerprint
    )
    assert (
        metadata["semantic_profiles"]["commercial-high"]["collection_name"]
        == "semantic-commercial-high"
    )
    assert metadata["semantic_profiles"]["oss-high"]["collection_name"] == "semantic-oss-high"


def test_strict_batch_indexing_refuses_writes_without_authoritative_summary(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    sqlite_store = _FakeSQLiteStore(summary_text=None)
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n", encoding="utf-8")

    indexer = SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=sqlite_store,
    )

    result = indexer.index_files_batch([source], require_summaries=True)

    assert result["files_indexed"] == 0
    assert result["files_blocked"] == 1
    assert result["missing_summary_chunk_ids"] == ["chunk-1"]
    assert indexer.qdrant.upserts == []


def test_strict_batch_indexing_refuses_stale_summary_contract(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    sqlite_store = _FakeSQLiteStore(
        summary_text="stale summary",
        summary_metadata={
            "is_authoritative": True,
            "profile_id": "oss-high",
            "prompt_fingerprint": "old-prompt",
        },
    )
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n")
    indexer = SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=sqlite_store,
    )

    result = indexer.index_files_batch(
        [source],
        require_summaries=True,
        expected_summary_contract={"profile_id": "oss-high", "prompt_fingerprint": "new-prompt"},
    )

    assert result["files_blocked"] == 1
    assert result["missing_summary_chunk_ids"] == ["chunk-1"]
    assert indexer.qdrant.upserts == []


@pytest.mark.parametrize("include_success", [False, True])
def test_batch_preparation_errors_are_failures_not_skips(monkeypatch, tmp_path, include_success):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n")
    indexer = SemanticIndexer(
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=_FakeSQLiteStore(summary_text="Synthetic summary"),
    )
    prepare = indexer._prepare_file_for_indexing
    failed = tmp_path / "bad.py"

    def prepare_with_failure(path):
        if path == failed:
            raise OSError("private input")
        return prepare(path)

    monkeypatch.setattr(indexer, "_prepare_file_for_indexing", prepare_with_failure)
    provenance = Mock()
    monkeypatch.setattr(indexer, "_write_collection_provenance_best_effort", provenance)
    result = indexer.index_files_batch([failed, source] if include_success else [failed])
    assert result["files_failed"] == 1
    assert result["files_skipped"] == 0
    assert result["files_indexed"] == int(include_success)
    provenance.assert_not_called()


@pytest.mark.parametrize("boundary", ["embedding", "qdrant", "upsert"])
def test_semantic_provider_errors_do_not_leak_payloads(monkeypatch, tmp_path, caplog, boundary):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n")
    indexer = SemanticIndexer(
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=_FakeSQLiteStore(summary_text="Synthetic summary"),
    )
    private = "synthetic-private-provider-payload"
    failure = Mock(side_effect=RuntimeError(private))
    if boundary == "upsert":
        monkeypatch.setattr(indexer.qdrant, "upsert", failure)

        def operation():
            return indexer.index_file(source)

    else:
        monkeypatch.setattr(indexer, "_provider_supports_provenance", lambda: False)
        if boundary == "embedding":
            monkeypatch.setattr(indexer, "_embed_texts", failure)
        else:
            indexer.qdrant.search = failure

        def operation():
            return list(indexer.query("synthetic query"))

    with pytest.raises(RuntimeError) as error:
        operation()
    assert private not in str(error.value)
    assert private not in caplog.text


def test_strict_preparation_includes_summary_text_in_embedding_input(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    sqlite_store = _FakeSQLiteStore(summary_text="Summarizes alpha and its input")
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n", encoding="utf-8")

    indexer = SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=sqlite_store,
    )

    prep = indexer._prepare_file_for_indexing(Path(source))

    assert prep is not None
    assert any("Summarizes alpha and its input" in text for text in prep["embedding_inputs"])
    assert any("return x + 1" in text for text in prep["embedding_inputs"])


def test_successful_strict_batch_indexing_persists_chunk_point_links(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch, chunk_id="chunk-link")
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    sqlite_store = _FakeSQLiteStore(summary_text="Summarizes alpha and its input")
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n", encoding="utf-8")

    indexer = SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=sqlite_store,
    )

    result = indexer.index_files_batch([source], require_summaries=True)

    assert result["files_indexed"] == 1
    assert {point["chunk_id"] for point in sqlite_store.semantic_points} == {
        "chunk-link:part:1:1",
        "sample.py:file-summary",
        "chunk-link",
    }
    assert all(point["profile_id"] == "oss-high" for point in sqlite_store.semantic_points)


def test_summary_change_during_vector_write_refuses_stale_links(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    sqlite_store = _FakeSQLiteStore(summary_text="original summary")
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n", encoding="utf-8")
    indexer = SemanticIndexer(
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=sqlite_store,
    )

    def replace_summary(_path, _points):
        sqlite_store.summary_text = "new summary"

    monkeypatch.setattr(indexer, "_upsert_points_batched", replace_summary)
    with pytest.raises(RuntimeError, match="summaries changed during embedding"):
        indexer.index_file(source)
    assert sqlite_store.semantic_points == []


def test_overlapping_summary_builds_use_distinct_vector_ids(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    sqlite_store = _FakeSQLiteStore(summary_text="old summary")
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n", encoding="utf-8")
    indexer = SemanticIndexer(
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=sqlite_store,
    )
    old_prep = indexer._prepare_file_for_indexing(source)
    sqlite_store.summary_text = "new summary"
    new_prep = indexer._prepare_file_for_indexing(source)
    written = []
    remote_points = {}

    def upsert(_path, points):
        written.append({int(point.id) for point in points})
        remote_points.update({int(point.id): point for point in points})

    monkeypatch.setattr(indexer, "_upsert_points_batched", upsert)

    def embeddings(prep):
        return [[0.1, 0.2, 0.3] for _ in prep["embedding_inputs"]]

    indexer._store_file_embeddings(source, new_prep, embeddings(new_prep))
    current_links = list(sqlite_store.semantic_points)
    with pytest.raises(RuntimeError, match="summaries changed during embedding"):
        indexer._store_file_embeddings(source, old_prep, embeddings(old_prep))

    assert written[0].isdisjoint(written[1])
    assert sqlite_store.semantic_points == current_links

    monkeypatch.setattr(indexer, "_provider_supports_provenance", lambda: False)
    monkeypatch.setattr(indexer, "_embed_texts", lambda *_args, **_kwargs: [[0.1, 0.2, 0.3]])
    monkeypatch.setattr(indexer, "_semantic_result_metadata", lambda: {})
    monkeypatch.setattr(indexer, "_rerank_query_results", lambda _text, rows, _limit: rows)
    stale = next(
        remote_points[point_id]
        for point_id in written[1]
        if "embedding_text" in remote_points[point_id].payload
    )
    current = next(
        remote_points[point_id]
        for point_id in written[0]
        if "embedding_text" in remote_points[point_id].payload
    )
    ranked = [
        SimpleNamespace(id=point.id, payload=point.payload, score=1.0 - index * 0.1)
        for index, point in enumerate((stale, current))
    ]
    indexer.qdrant.search = lambda **kwargs: ranked[
        kwargs["offset"] : kwargs["offset"] + kwargs["limit"]
    ]

    visible = list(indexer.query("alpha", limit=1))
    assert len(visible) == 1
    assert visible[0]["embedding_text"] == current.payload["embedding_text"]

    del indexer.qdrant.search
    indexer.qdrant.query_points = lambda **kwargs: SimpleNamespace(
        points=ranked[kwargs["offset"] : kwargs["offset"] + kwargs["limit"]]
    )
    visible = list(indexer.query("alpha", limit=1))
    assert len(visible) == 1
    assert visible[0]["embedding_text"] == current.payload["embedding_text"]


def test_preflight_blocker_prevents_any_qdrant_upsert(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    _patch_chunk_file(monkeypatch)
    registry = SemanticProfileRegistry.from_raw(_sample_profiles(), "oss-high")
    sqlite_store = _FakeSQLiteStore(summary_text="Summarizes alpha and its input")
    source = tmp_path / "sample.py"
    source.write_text("def alpha(x):\n    return x + 1\n", encoding="utf-8")

    indexer = SemanticIndexer(
        collection="code-index",
        qdrant_path=":memory:",
        profile_registry=registry,
        semantic_profile="oss-high",
        sqlite_store=sqlite_store,
    )

    result = indexer.index_files_batch(
        [source],
        require_summaries=True,
        semantic_preflight={
            "can_write_semantic_vectors": False,
            "blocker": {"code": "collection_missing", "message": "Collection missing"},
        },
    )

    assert result["files_blocked"] == 1
    assert indexer.qdrant.upserts == []


def test_ensure_qdrant_collection_creates_missing_collection():
    client = _FakeQdrantClient()

    result = ensure_qdrant_collection(
        client,
        collection_name="semantic-oss-high",
        expected_dimension=4096,
        distance_metric="cosine",
        allow_recreate=False,
    )

    assert result.status == "created"
    assert "semantic-oss-high" in client.collections


def test_ensure_qdrant_collection_blocks_shape_mismatch_when_recreate_disallowed():
    client = _FakeQdrantClient()
    distance = SemanticIndexer.resolve_qdrant_distance("dot")
    client.collections["semantic-oss-high"] = (1024, distance)

    result = ensure_qdrant_collection(
        client,
        collection_name="semantic-oss-high",
        expected_dimension=4096,
        distance_metric="cosine",
        allow_recreate=False,
    )

    assert result.status == "blocked"
    assert result.actual_dimension == 1024


def _bare_reconcile_indexer(client, *, active_dimension: int):
    """A SemanticIndexer wired for the reconcile path without the heavy __init__.

    Attestation is stubbed to succeed (compatible probe); the collection-shape
    validation and recreate/persist behavior under test are the REAL methods.
    """
    indexer = SemanticIndexer.__new__(SemanticIndexer)
    indexer._qdrant_available = True
    indexer.qdrant = client
    indexer.collection = "semantic-oss-high"
    indexer.embedding_dimension = active_dimension
    indexer.distance_metric = "cosine"
    indexer._writes_prepared = False
    indexer._attestation = None

    writes: list = []
    attestation = SimpleNamespace(ok=True, to_dict=lambda: {"ok": True})
    indexer._provider_supports_provenance = lambda: True
    indexer._attest_active_profile = lambda **_kw: attestation
    indexer._attested_metadata = lambda _att: {
        "attested": True,
        "model_dimension": indexer.embedding_dimension,
    }
    indexer._atomic_write_metadata = lambda meta: writes.append(meta)
    return indexer, writes


def test_reconcile_compatible_probe_over_profile_migrated_shape_requires_reindex():
    """N1: a COMPATIBLE probe over a profile-migrated (dimension-changed) collection
    must NOT persist attested metadata over the stale shape.

    Repro: active profile is now 8-d and the provider attests OK, but the existing
    collection is the stale 16-d v9 one. Without ``allow_reindex`` the reconcile must
    return ``reindex_required`` and mutate/persist nothing; with ``allow_reindex`` it
    recreates to the active shape FIRST, then persists under the verified attestation.
    """
    cosine = SemanticIndexer.resolve_qdrant_distance("cosine")

    # ---- allow_reindex=False: reindex_required, nothing persisted / mutated ----
    client = _FakeQdrantClient()
    client.collections["semantic-oss-high"] = (16, cosine)  # stale v9 16-d shape
    indexer, writes = _bare_reconcile_indexer(client, active_dimension=8)

    result = indexer.reconcile_existing_collection()

    assert result["status"] == "reindex_required"
    assert "reindex" in result["message"].lower()
    # The bug was persisting attested=True (model_dimension=8) over the 16-d shape.
    assert writes == []
    assert client.collections["semantic-oss-high"] == (16, cosine)  # untouched
    assert indexer._writes_prepared is False

    # ---- allow_reindex=True: recreate to active shape, THEN persist attested ----
    client = _FakeQdrantClient()
    client.collections["semantic-oss-high"] = (16, cosine)
    indexer, writes = _bare_reconcile_indexer(client, active_dimension=8)

    result = indexer.reconcile_existing_collection(allow_reindex=True)

    assert result["status"] == "reindexed"
    assert client.collections["semantic-oss-high"] == (8, cosine)  # rebuilt to active dim
    # Persisted exactly once, AFTER the recreate (so never over the stale shape).
    assert writes == [{"attested": True, "model_dimension": 8}]
    assert indexer._writes_prepared is True


def test_reconcile_compatible_probe_matching_shape_still_reconciles():
    """Guard: the N1 shape gate does not disturb the normal compatible path when the
    live collection already matches the active shape."""
    cosine = SemanticIndexer.resolve_qdrant_distance("cosine")
    client = _FakeQdrantClient()
    client.collections["semantic-oss-high"] = (8, cosine)  # already at active shape
    indexer, writes = _bare_reconcile_indexer(client, active_dimension=8)

    result = indexer.reconcile_existing_collection()

    assert result["status"] == "reconciled"
    assert writes == [{"attested": True, "model_dimension": 8}]
    assert indexer._writes_prepared is True


@pytest.mark.parametrize(
    "metadata, sent, refused",
    [
        ({"api_key_env": "OWN_KEY"}, "synthetic-own-key", False),
        ({"api_key_env": "UNSET_KEY"}, "vllm-local", False),
        ({"api_key_env": " "}, "synthetic-openai-key", False),
        ({}, "synthetic-openai-key", False),
        # The other way to write the address and the name of its key.
        ({"api_key_env": "OWN_KEY", "other_api_key_env": "OTHER"}, "synthetic-own-key", False),
        ({"other_api_key_env": "OWN_KEY"}, None, True),
    ],
)
@pytest.mark.parametrize("pair", ["openai", "embedding"])
def test_the_embedding_endpoint_gets_only_the_key_its_profile_names(
    monkeypatch, tmp_path, pair, metadata, sent, refused
):
    from mcp_server.config.settings import ModelEndpointRefused
    from mcp_server.utils.embedding_providers import create_embedding_provider

    pytest.importorskip("openai")
    _patch_indexer_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        semantic_indexer_module, "create_embedding_provider", create_embedding_provider
    )
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai-key")
    monkeypatch.setenv("OWN_KEY", "synthetic-own-key")
    other = {"openai": "embedding", "embedding": "openai"}[pair]
    metadata = {
        key.replace("other_api", f"{other}_api") if "other" in key else f"{pair}_{key}": value
        for key, value in {"api_base": "http://127.0.0.1:9/v1", **metadata}.items()
    }
    profile = SemanticProfile.from_dict(
        "local",
        {
            "provider": "openai_compatible",
            "model_name": "m",
            "model_version": "1",
            "vector_dimension": 2,
            "distance_metric": "cosine",
            "normalization_policy": "provider-default",
            "chunk_schema_version": "1",
            "chunker_version": "fixture",
            "build_metadata": metadata,
        },
    )
    if refused:
        with pytest.raises(ModelEndpointRefused, match=f"{pair}_api_key_env"):
            SemanticIndexer(qdrant_path=":memory:", profile=profile)
        return
    client = SemanticIndexer(qdrant_path=":memory:", profile=profile).embedding_client.client
    assert (client.api_key, str(client.base_url)) == (sent, "http://127.0.0.1:9/v1/")


def test_a_profile_name_without_profile_settings_is_refused(monkeypatch, tmp_path):
    _patch_indexer_runtime(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="'oss_high'"):
        SemanticIndexer(qdrant_path=":memory:", semantic_profile="oss_high")
