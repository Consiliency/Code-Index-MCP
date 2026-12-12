"""Offline contract for the live benchmark adapter, with no network or model calls."""

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

DRIVER = (
    Path(__file__).resolve().parents[1]
    / "benchmarks/retrieval_eval/runs/inferbound-v10/run_inference_gate.py"
)


@pytest.fixture(scope="module")
def gate():
    return SimpleNamespace(**runpy.run_path(str(DRIVER)))


def test_rrf_assigns_one_vote_and_compacts_each_channel(gate):
    # A wins on lexical and B wins on dense. The exact tie breaks by file ID.
    assert gate.fuse_file_rankings([["a", "b"], ["b", "b", "a"]]) == ["a", "b"]
    assert gate.fuse_file_rankings([["b", "b", "a"], ["a", "b"]]) == ["a", "b"]


@pytest.fixture
def provider_arms(gate, monkeypatch):
    qdrant = pytest.importorskip("qdrant_client")
    from mcp_server.utils import embedding_providers

    def build(points=(), *, local_client=None):
        calls = []

        def query_points(*, collection_name, query, query_filter, with_payload, offset, limit):
            assert collection_name == "frozen" and query == [1.0] and with_payload
            assert {c.key for c in query_filter.must_not} == {"__provenance__", "is_deleted"}
            calls.append(offset)
            return SimpleNamespace(points=points[offset : offset + limit])

        client = local_client or SimpleNamespace(query_points=query_points)
        monkeypatch.setattr(qdrant, "QdrantClient", lambda **kwargs: client)
        monkeypatch.setattr(
            embedding_providers,
            "create_embedding_provider",
            lambda *args, **kwargs: SimpleNamespace(embed=lambda texts, input_type: [[1.0]]),
        )
        arms = gate.build_provider_arms(
            ["A.py", "a.py"],
            SimpleNamespace(rank=lambda text: ["a.py", "A.py"]),
            embed_base_url="unused",
            embed_model="fixture",
            embed_api_key="",
            embed_dim=1,
            qdrant_host="unused",
            qdrant_port=0,
            collection="frozen",
            rerank_url="unused",
            corpus_commit="unused",
            top_k=2,
            include_rerank=False,
        )
        return arms, calls

    return build


def _point(score, **payload):
    return SimpleNamespace(score=score, payload=payload)


def test_dense_backfills_unique_live_files_before_fusion(provider_arms):
    arms, calls = provider_arms(
        [
            _point(1, __provenance__=True),
            _point(1, is_deleted=True, relative_path="dead"),
            _point(0.9, relative_path="A.py"),
            _point(0.8, relative_path="A.py"),
            _point(0.7, file="a.py"),
        ]
    )
    assert arms["dense"].fn({"query": "q"}) == [("A.py", 0.9), ("a.py", 0.7)]
    assert calls == [0, 2, 4]
    assert arms["hybrid"].fn({"query": "q"}) == ["A.py", "a.py"]


@pytest.mark.parametrize(
    "point", [_point(1), _point(1, file="foreign"), _point(float("nan"), file="a.py")]
)
def test_provider_rejects_unbound_or_invalid_hits(provider_arms, point):
    arms, _ = provider_arms([point])
    with pytest.raises(ValueError):
        arms["dense"].fn({"query": "q"})


def test_dense_bounds_work_for_chunk_heavy_files(provider_arms):
    arms, calls = provider_arms([_point(1, file="A.py")] * 100)
    assert arms["dense"].fn({"query": "q"}) == [("A.py", 1.0)]
    assert calls == list(range(0, 16, 2))


def test_pinned_client_filters_and_pages_in_memory(provider_arms):
    qdrant = pytest.importorskip("qdrant_client")
    models = qdrant.models
    client = qdrant.QdrantClient(":memory:")
    try:
        client.create_collection(
            "frozen", vectors_config=models.VectorParams(size=1, distance=models.Distance.DOT)
        )
        payloads = [
            {"__provenance__": True},
            {"is_deleted": True, "relative_path": "dead"},
            {"relative_path": "A.py"},
            {"relative_path": "A.py"},
            {"relative_path": "a.py"},
        ]
        client.upsert(
            "frozen",
            points=[
                models.PointStruct(id=i, vector=[5.0 - i], payload=payload)
                for i, payload in enumerate(payloads)
            ],
        )
        arms, _ = provider_arms(local_client=client)
        assert arms["dense"].fn({"query": "q"}) == [("A.py", 3.0), ("a.py", 1.0)]
    finally:
        client.close()
