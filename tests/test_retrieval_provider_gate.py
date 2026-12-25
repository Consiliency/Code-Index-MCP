"""Offline contract for the live benchmark adapter, with no network or model calls."""

import importlib.util
import io
import json
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from mcp_server.artifacts import semantic_profiles
from mcp_server.benchmarks.retrieval_eval_harness import ArmSpec, FrozenEval
from mcp_server.config import settings
from mcp_server.interfaces.inference_contracts import (
    EmbeddingItem,
    EmbeddingItemStatus,
    EmbeddingResponseV1,
    ProvenanceField,
)

DRIVER = (
    Path(__file__).resolve().parents[1]
    / "benchmarks/retrieval_eval/runs/inferbound-v10/run_inference_gate.py"
)


@pytest.fixture(scope="module")
def gate() -> ModuleType:
    spec = importlib.util.spec_from_file_location("inference_gate", DRIVER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def frozen(gate: ModuleType, tmp_path: Path) -> FrozenEval:
    return FrozenEval(
        eval_dir=tmp_path,
        queries=[{"id": "q", "query": "a", "relevant_ids": ["a.py"]}],
        corpus_manifest={"commit": "fixture"},
        thresholds={
            "min_quality": {"ndcg@10": {}, "mrr": {}, "recall@50": {}},
            "max_latency_ms": {"p95": {}},
            "max_error_rate": 0,
            "max_zero_result_rate": 0,
            "max_commercial_egress_fraction": 0,
            "decision_algorithm": "fixture",
        },
        manifest={},
        dataset_sha256="dataset",
        corpus_sha256=gate.corpus_path_digest(["A.py", "a.py"]),
        thresholds_sha256="thresholds",
    )


def test_rrf_assigns_one_vote_and_compacts_each_channel(gate):
    # A wins on lexical and B wins on dense. The exact tie breaks by file ID.
    assert gate.fuse_file_rankings([["a", "b"], ["b", "b", "a"]]) == ["a", "b"]
    assert gate.fuse_file_rankings([["b", "b", "a"], ["a", "b"]]) == ["a", "b"]


def _embedding(model: str) -> EmbeddingResponseV1:
    return EmbeddingResponseV1(
        provider="openai_compatible",
        served_model_id=ProvenanceField.reported(model),
        model_revision=ProvenanceField.unknown(),
        dimension=ProvenanceField.reported(1),
        role=ProvenanceField.declared("query"),
        normalization=ProvenanceField.unknown(),
        processor_id=ProvenanceField.unknown(),
        items=[EmbeddingItem(index=0, vector=[1.0])],
    )


@pytest.fixture
def provider_arms(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., tuple[dict[str, ArmSpec], list[int]]]:
    qdrant = pytest.importorskip("qdrant_client")
    from mcp_server.utils import embedding_providers

    def build(
        points: Sequence[Any] = (),
        *,
        local_client: Any = None,
        include_rerank: bool = False,
        embedding: EmbeddingResponseV1 | None = None,
    ) -> tuple[dict[str, ArmSpec], list[int]]:
        calls: list[int] = []

        def query_points(
            *,
            collection_name: str,
            query: list[float],
            query_filter: Any,
            with_payload: bool,
            offset: int,
            limit: int,
        ) -> SimpleNamespace:
            assert collection_name == "frozen" and query == [1.0] and with_payload
            assert {c.key for c in query_filter.must_not} == {"__provenance__", "is_deleted"}
            calls.append(offset)
            return SimpleNamespace(points=points[offset : offset + limit])

        client = local_client or SimpleNamespace(query_points=query_points)
        monkeypatch.setattr(qdrant, "QdrantClient", lambda **kwargs: client)
        monkeypatch.setattr(
            embedding_providers,
            "create_embedding_provider",
            lambda *args, **kwargs: SimpleNamespace(
                embed_with_provenance=lambda texts, input_type: embedding or _embedding("fixture")
            ),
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
            rerank_url="http://fixture.invalid/rerank",
            corpus_commit="unused",
            top_k=2,
            include_rerank=include_rerank,
        )
        return arms, calls

    return build


@pytest.mark.parametrize("field", ["served_model_id", "dimension", "role"])
def test_query_provenance_checked_before_search(provider_arms: Any, field: str) -> None:
    response = _embedding("fixture")
    setattr(response, field, ProvenanceField.reported("different"))
    arms, calls = provider_arms(embedding=response)
    with pytest.raises(ValueError, match="query embedding"):
        arms["dense"].fn({"query": "q"})
    assert calls == []


def test_failed_embedding_never_reaches_search(provider_arms: Any) -> None:
    response = _embedding("fixture")
    response.items[0].status = EmbeddingItemStatus.ERROR
    arms, calls = provider_arms(embedding=response)
    with pytest.raises(RuntimeError):
        arms["hybrid"].fn({"query": "q"})
    assert calls == []


@pytest.fixture
def rerank_reply(gate: ModuleType, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Drive the real endpoint adapter with an in-memory rerank.v1 reply."""
    reply = {
        "contract_version": "rerank.v1",
        "provider": "fixture",
        "model_id": "fixture",
        "model_revision": "1",
        "results": [
            {"candidate_id": "cand-0", "status": "succeeded", "score": 0.0},
            {"candidate_id": "cand-1", "status": "succeeded", "score": -1.0},
        ],
    }

    def respond(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        assert isinstance(request.data, bytes)
        body = json.loads(request.data)
        return io.BytesIO(json.dumps({"request_id": body["request_id"], **reply}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", respond)
    monkeypatch.setattr(gate, "load_doc_content", lambda commit, doc: "text " + doc)
    return reply


@pytest.mark.parametrize(("failed", "status"), [(1, "failed"), (2, "failed"), (1, "succeeded")])
def test_incomplete_rerank_counts_as_error(
    gate: ModuleType,
    frozen: FrozenEval,
    provider_arms: Any,
    rerank_reply: dict,
    failed: int,
    status: str,
) -> None:
    for item in rerank_reply["results"][:failed]:
        item.update(status=status, score=None)
    arms, _ = provider_arms(include_rerank=True)
    run = gate.RetrievalBenchmarkHarness(frozen, arms).run()
    metrics = run["arms"]["hybrid_rerank"]
    assert metrics["error_rate"] == 1
    assert metrics["zero_result_rate"] == 0
    assert all(d["n_scored"] == 0 for d in metrics["depths"].values())
    assert gate.compute_verdict(frozen.thresholds, run["arms"], {})["verdict"] == "rejected"


@pytest.mark.parametrize(
    "change",
    [
        {"score": float("nan")},
        {"score": float("inf")},
        {"score": True},
        {"score": "1"},
        {"candidate_id": "cand-1"},
        {"candidate_id": "foreign"},
        {"status": "bogus"},
    ],
)
def test_malformed_rerank_invalidates_run(
    gate: ModuleType, frozen: FrozenEval, provider_arms: Any, rerank_reply: dict, change: dict
) -> None:
    rerank_reply["results"][0].update(change)
    arms, _ = provider_arms(include_rerank=True)
    with pytest.raises(gate.InvalidRankingError):
        gate.RetrievalBenchmarkHarness(frozen, arms).run()


@pytest.mark.parametrize("fault", ["all_nan", "missing_candidate", "wrong_request"])
def test_invalid_rerank_never_writes_a_verdict(
    gate: ModuleType, offline_gate: SimpleNamespace, rerank_reply: dict, fault: str
) -> None:
    if fault == "all_nan":
        for item in rerank_reply["results"]:
            item["score"] = float("nan")
    elif fault == "missing_candidate":
        rerank_reply["results"].pop()
    else:
        rerank_reply["request_id"] = "unrelated"
    with pytest.raises(gate.InvalidRankingError):
        offline_gate.run()
    assert not gate.OUT.exists()


def test_rerank_permits_unchanged_order_and_maps_reordered_ids(
    provider_arms: Any, rerank_reply: dict
) -> None:
    arms, _ = provider_arms(include_rerank=True)
    rank = arms["hybrid_rerank"].fn
    rerank_reply["results"].reverse()
    assert rank({"query": "q"}) == ["a.py", "A.py"]
    rerank_reply["results"][0]["score"] = 1.0
    assert rank({"query": "q"}) == ["A.py", "a.py"]


@pytest.mark.parametrize(
    ("status", "score", "expected"),
    [("failed", None, False), ("succeeded", float("nan"), False), ("succeeded", 0.0, True)],
)
def test_probe_requires_a_scored_candidate(
    gate: ModuleType, rerank_reply: dict, status: str, score: float | None, expected: bool
) -> None:
    rerank_reply["results"].pop()
    rerank_reply["results"][0].update(status=status, score=score)
    assert gate.rerank_probe("http://fixture.invalid/rerank") is expected


@pytest.mark.parametrize("field", ["provider", "model_id", "model_revision"])
@pytest.mark.parametrize("value", [None, " ", "unknown", 1])
def test_probe_requires_reported_identity(
    gate: ModuleType, rerank_reply: dict, field: str, value: Any
) -> None:
    rerank_reply["results"].pop()
    rerank_reply[field] = value
    assert not gate.rerank_probe("http://fixture.invalid/rerank")


@pytest.mark.parametrize("field", ["provider", "model_id", "model_revision"])
def test_reranker_identity_stays_pinned_across_queries(
    gate: ModuleType, provider_arms: Any, rerank_reply: dict, field: str
) -> None:
    arms, _ = provider_arms(include_rerank=True)
    rank = arms["hybrid_rerank"].fn
    rank({"query": "first"})
    rerank_reply[field] = "changed"
    with pytest.raises(gate.InvalidRankingError):
        rank({"query": "second"})


@pytest.fixture
def offline_gate(
    gate: ModuleType, frozen: FrozenEval, monkeypatch: pytest.MonkeyPatch, rerank_reply: dict
) -> SimpleNamespace:
    """Run main against synthetic inputs and a temporary output only."""
    qdrant = pytest.importorskip("qdrant_client")
    from mcp_server.utils import embedding_providers

    profile_config = {
        "provider": "openai_compatible",
        "model_name": "voyage-code-3",
        "model_version": "fixture",
        "vector_dimension": 1,
        "distance_metric": "cosine",
        "normalization_policy": "provider-default",
        "chunk_schema_version": "1",
        "chunker_version": "1",
    }
    config = SimpleNamespace(
        get_semantic_profiles_config=lambda: {"fixture": profile_config},
        get_semantic_default_profile=lambda: "fixture",
    )
    monkeypatch.setattr(settings, "get_settings", lambda: config)
    profile = semantic_profiles.SemanticProfile.from_dict("fixture", profile_config)
    manifest = {
        "provenance_version": gate.PROVENANCE_VERSION,
        "collection": "frozen",
        "indexed_commit": frozen.corpus_manifest["commit"],
        "corpus_sha256": frozen.corpus_sha256,
        "profile_fingerprint": profile.compatibility_fingerprint,
        "provider_id": "voyage-code-3",
        "provider_revision": "unknown",
        "point_set_id": "initial",
        "written_at": "initial",
    }
    env = {"SEMANTIC_COLLECTION_NAME": "frozen", "SEMANTIC_VECTOR_DIMENSION": "1"}
    state = SimpleNamespace(
        manifests=[manifest, manifest.copy()],
        responses=[_embedding("voyage-code-3") for _ in range(3)],
        events=[],
        env=env,
        requested_models=[],
        profile_config=profile_config,
        probe_reply={**rerank_reply, "results": [rerank_reply["results"][0].copy()]},
    )

    respond = urllib.request.urlopen

    def probe_or_query(request: urllib.request.Request, timeout: float) -> Any:
        assert isinstance(request.data, bytes)
        if json.loads(request.data)["request_id"] == "probe-rerank":
            body = {"request_id": "probe-rerank", **state.probe_reply}
            return io.BytesIO(json.dumps(body).encode())
        return respond(request, timeout=timeout)

    def read(client: Any, collection: str) -> dict | None:
        assert client is state.client and collection == "frozen"
        state.events.append("read")
        return state.manifests.pop(0)

    def embed(texts: list[str], input_type: str) -> EmbeddingResponseV1:
        assert texts == ["a"] and input_type == "query"
        state.events.append("embed")
        return state.responses.pop(0)

    def search(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["collection_name"] == "frozen"
        state.events.append("search")
        return SimpleNamespace(points=[_point(1, file="a.py"), _point(0.5, file="A.py")])

    def create_provider(provider: str, model: str, dim: int, **kwargs: Any) -> SimpleNamespace:
        state.requested_models.append(model)
        return SimpleNamespace(embed_with_provenance=embed)

    def create_client(**kwargs: Any) -> SimpleNamespace:
        state.client = SimpleNamespace(query_points=search)
        return state.client

    monkeypatch.setattr(gate, "os", SimpleNamespace(environ=env))
    monkeypatch.setattr(gate, "load_frozen_eval", lambda path: frozen)
    monkeypatch.setattr(gate, "reconstruct_corpus", lambda manifest: ["A.py", "a.py"])
    monkeypatch.setattr(gate, "probe", lambda *args: True)
    monkeypatch.setattr(urllib.request, "urlopen", probe_or_query)
    monkeypatch.setattr(gate, "read_live_collection_provenance", read)
    monkeypatch.setattr(gate, "OUT", frozen.eval_dir / "synthetic.json")
    monkeypatch.setattr(
        gate, "subprocess", SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(stdout="fixture"))
    )
    monkeypatch.setattr(qdrant, "QdrantClient", create_client)
    monkeypatch.setattr(embedding_providers, "create_embedding_provider", create_provider)

    def run() -> dict:
        gate.main()
        return json.loads(gate.OUT.read_text())

    state.run = run
    return state


def _assert_unverified(result: dict) -> None:
    assert result["provenance_verified"] is False
    assert result["verdict"] == "dark_opt_in"
    assert set(result["arms_ran"]) == {"lexical"}
    assert set(result["arms_not_run"]) == {"dense", "hybrid", "hybrid_rerank"}
    assert all("provenance_mismatch" in msg for msg in result["arms_not_run"].values())


@pytest.mark.parametrize("explicit_pin", [False, True])
def test_stable_old_recipe_is_rejected_at_intake(
    offline_gate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, explicit_pin: bool
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(semantic_profiles, "EMBEDDING_INPUT_RECIPE", "old-recipe")
        old = semantic_profiles.SemanticProfile.from_dict("fixture", offline_gate.profile_config)
    for manifest in offline_gate.manifests:
        manifest["profile_fingerprint"] = old.compatibility_fingerprint
    if explicit_pin:
        offline_gate.env["EXPECTED_PROFILE_FINGERPRINT"] = old.compatibility_fingerprint
    result = offline_gate.run()
    _assert_unverified(result)
    assert result["provenance_check"]["reason_code"] == "provenance_profile_mismatch"
    assert offline_gate.events == ["read"]
    assert not offline_gate.requested_models


@pytest.mark.parametrize(
    "env",
    [
        {"EXPECTED_PROFILE_FINGERPRINT": "other"},
        {"SEMANTIC_VECTOR_DIMENSION": "2"},
        {"SEMANTIC_EMBEDDING_MODEL": "other", "EXPECTED_PROVIDER_ID": "other"},
    ],
)
def test_incompatible_query_profile_fails_before_search(
    offline_gate: SimpleNamespace, env: dict
) -> None:
    offline_gate.env.update(env)
    if "EXPECTED_PROVIDER_ID" in env:
        for manifest in offline_gate.manifests:
            manifest["provider_id"] = env["EXPECTED_PROVIDER_ID"]
    _assert_unverified(offline_gate.run())
    assert offline_gate.events == ["read"]
    assert not offline_gate.requested_models


def test_unresolvable_production_profile_fails_closed(offline_gate: SimpleNamespace) -> None:
    offline_gate.profile_config.clear()
    _assert_unverified(offline_gate.run())
    assert not offline_gate.requested_models


def test_matching_fingerprint_requires_compatible_provider(offline_gate: SimpleNamespace) -> None:
    offline_gate.profile_config["provider"] = "voyage"
    profile = semantic_profiles.SemanticProfile.from_dict("fixture", offline_gate.profile_config)
    for manifest in offline_gate.manifests:
        manifest["profile_fingerprint"] = profile.compatibility_fingerprint
    _assert_unverified(offline_gate.run())
    assert not offline_gate.requested_models


def test_offline_run_never_resolves_production_profile(
    gate: ModuleType, offline_gate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "probe", lambda *args: False)
    monkeypatch.setattr(settings, "get_settings", lambda: pytest.fail("offline profile lookup"))
    result = offline_gate.run()
    assert result["provenance_verified"] == "not_applicable"
    assert set(result["arms_ran"]) == {"lexical"}
    assert offline_gate.events == []


@pytest.mark.parametrize("field", ["provider", "model_id", "model_revision"])
@pytest.mark.parametrize("change", ["missing", "empty", "drift"])
def test_invalid_identity_after_probe_never_writes_a_verdict(
    gate: ModuleType, offline_gate: SimpleNamespace, rerank_reply: dict, field: str, change: str
) -> None:
    if change == "missing":
        rerank_reply.pop(field)
    else:
        rerank_reply[field] = "" if change == "empty" else "different"
    with pytest.raises(gate.InvalidRankingError):
        offline_gate.run()
    assert not gate.OUT.exists()


def test_missing_probe_identity_skips_only_reranking(offline_gate: SimpleNamespace) -> None:
    offline_gate.probe_reply["model_revision"] = None
    result = offline_gate.run()
    assert result["verdict"] == "dark_opt_in"
    assert set(result["arms_not_run"]) == {"hybrid_rerank"}
    assert result["reranker_identity"] is None


def test_default_model_must_match_before_running(offline_gate: SimpleNamespace) -> None:
    offline_gate.manifests[0]["provider_id"] = "other"
    result = offline_gate.run()
    _assert_unverified(result)
    assert result["provenance_check"]["expected_provider_id"] == "voyage-code-3"
    assert offline_gate.events == ["read"]


@pytest.mark.parametrize(
    "served", [ProvenanceField.reported("other"), ProvenanceField.declared("voyage-code-3")]
)
def test_last_query_cannot_use_a_drifted_or_unreported_model(
    offline_gate: SimpleNamespace, served: ProvenanceField
) -> None:
    offline_gate.responses[-1].served_model_id = served
    result = offline_gate.run()
    _assert_unverified(result)
    assert result["provenance_check"]["reason_code"] == "provenance_provider_mismatch"
    assert offline_gate.events.count("search") == 2


def test_concrete_revision_must_match_query(offline_gate: SimpleNamespace) -> None:
    for manifest in offline_gate.manifests:
        manifest["provider_revision"] = "r1"
    for response in offline_gate.responses:
        response.model_revision = ProvenanceField.reported("r1")
    offline_gate.responses[1].model_revision = ProvenanceField.reported("r2")
    _assert_unverified(offline_gate.run())
    assert offline_gate.events.count("search") == 1


@pytest.mark.parametrize(
    "field", [None, "point_set_id", "profile_fingerprint", "provider_revision", "written_at"]
)
def test_final_collection_must_still_match_the_initial_pin(
    offline_gate: SimpleNamespace, field: str | None
) -> None:
    if field is None:
        offline_gate.manifests[-1] = None
    else:
        offline_gate.manifests[-1][field] = "changed"
    _assert_unverified(offline_gate.run())
    assert offline_gate.events == ["read", *(["embed", "search"] * 3), "read"]


@pytest.mark.parametrize("alias", [None, "request-alias"])
def test_stable_collection_and_served_model_allow_metrics(
    offline_gate: SimpleNamespace, alias: str | None
) -> None:
    if alias:
        offline_gate.env.update(
            SEMANTIC_EMBEDDING_MODEL=alias, EXPECTED_PROVIDER_ID="voyage-code-3"
        )
    result = offline_gate.run()
    assert result["provenance_verified"] is True
    assert result["verdict"] == "ready"
    assert result["arms_not_run"] == {}
    assert result["reranker_identity"] == {
        "provider": "fixture",
        "model_id": "fixture",
        "model_revision": "1",
    }
    assert result["provenance_check"]["expected_profile_fingerprint"] == (
        result["provenance_check"]["manifest"]["profile_fingerprint"]
    )
    assert offline_gate.requested_models == [alias or "voyage-code-3"]
    assert offline_gate.events == ["read", *(["embed", "search"] * 3), "read"]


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


@pytest.mark.parametrize("collection", [None, " ", "code-embeddings"])
def test_no_provider_probe_without_dedicated_collection(
    gate: ModuleType,
    offline_gate: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    collection: str | None,
) -> None:
    offline_gate.env.pop("SEMANTIC_COLLECTION_NAME")
    if collection is not None:
        offline_gate.env["SEMANTIC_COLLECTION_NAME"] = collection
    monkeypatch.setattr(gate, "probe", lambda *args: pytest.fail("unexpected provider probe"))
    monkeypatch.setattr(gate, "rerank_probe", lambda *a, **kw: pytest.fail("unexpected rerank"))
    if collection == "code-embeddings":
        with pytest.raises(SystemExit, match="dedicated evaluation"):
            offline_gate.run()
        assert not gate.OUT.exists()
    else:
        result = offline_gate.run()
        assert result["verdict"] == "dark_opt_in"
        assert result["arms_ran"].keys() == {"lexical"}
        assert all(v is None for v in result["live_services"].values())
        assert "Offline" in result["provenance_check"]["reason"]


def test_preserve_previous_output_before_probing(
    gate: ModuleType, offline_gate: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate.OUT.write_bytes(b"original")
    monkeypatch.setattr(gate, "probe", lambda *args: pytest.fail("unexpected provider probe"))
    with pytest.raises(SystemExit, match="unused INFERENCE_GATE_OUTPUT"):
        offline_gate.run()
    assert gate.OUT.read_bytes() == b"original"
