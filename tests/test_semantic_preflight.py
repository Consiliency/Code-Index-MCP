"""Tests for semantic preflight readiness checks."""

import http.client
import io
import socketserver
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib import error

import pytest

from mcp_server.config.settings import HIDDEN_ADDRESS, Settings, shown_address, voyage_api_key
from mcp_server.setup import semantic_preflight
from mcp_server.setup.semantic_preflight import (
    ServiceStatus,
    bootstrap_active_profile_collection,
    check_embedding_smoke,
    check_enrichment_chat,
    check_openai_compatible,
    check_qdrant,
    check_qdrant_collection,
    run_semantic_preflight,
    summarize_collection_bootstrap,
)


@pytest.fixture(autouse=True)
def _qdrant_api_key(monkeypatch):
    """Server-mode Qdrant fails closed without a key; tests/test_qdrant_api_key.py covers that."""
    monkeypatch.setenv("QDRANT_API_KEY", "test-qdrant-key")
    monkeypatch.delenv("QDRANT_REQUIRE_API_KEY", raising=False)


def _ready_check(name: str) -> SimpleNamespace:
    return SimpleNamespace(
        ok=True,
        name=name,
        message="ok",
        status=ServiceStatus.READY,
        details={},
        fixes=[],
    )


def _semantic_settings() -> Settings:
    return Settings(
        semantic_search_enabled=True,
        semantic_profiles_json="""
        {
          "oss_high": {
            "provider": "openai_compatible",
            "model_name": "Qwen/Qwen3-Embedding-8B",
            "model_version": "1",
            "vector_dimension": 4096,
            "distance_metric": "cosine",
            "normalization_policy": "provider-default",
            "chunk_schema_version": "v1",
            "chunker_version": "chunker@1",
            "build_metadata": {
              "embedding_api_base": "http://profile-embed:8001/v1",
              "embedding_model_name": "Qwen/Qwen3-Embedding-8B",
              "embedding_api_key_env": "EMBEDDING_KEY",
              "enrichment_api_base": "http://profile-enrich:8002/v1",
              "enrichment_model_name": "chat",
              "enrichment_api_key_env": "ENRICHMENT_KEY",
              "collection_name": "ci__repo__oss-high__workspace"
            }
          }
        }
        """,
        semantic_default_profile="oss_high",
    )


def test_check_qdrant_unreachable_returns_unreachable():
    result = check_qdrant("http://127.0.0.1:65531", timeout_s=0.1)
    assert result.status == ServiceStatus.UNREACHABLE


def test_check_openai_compatible_unreachable_returns_unreachable():
    result = check_openai_compatible("http://127.0.0.1:65532/v1", timeout_s=0.1)
    assert result.status == ServiceStatus.UNREACHABLE


def test_run_semantic_preflight_disabled_returns_disabled_report():
    settings = Settings(semantic_search_enabled=False)
    report = run_semantic_preflight(settings=settings, strict=False)
    assert report.overall_ready is False
    assert report.can_write_semantic_vectors is False
    assert report.qdrant.status == ServiceStatus.DISABLED
    assert report.embedding.status == ServiceStatus.DISABLED
    assert report.enrichment.status == ServiceStatus.DISABLED
    assert report.collection.status == ServiceStatus.DISABLED
    assert report.blocker is not None
    assert report.blocker.code == "semantic_disabled"


def test_run_semantic_preflight_prefers_profile_embedding_endpoint_over_global_fallback():
    settings = Settings(
        semantic_search_enabled=True,
        openai_api_base="http://global-fallback:9000/v1",
        semantic_profiles_json="""
        {
          "oss_high": {
            "provider": "openai_compatible",
            "model_name": "Qwen/Qwen3-Embedding-8B",
            "model_version": "1",
            "vector_dimension": 4096,
            "distance_metric": "cosine",
            "normalization_policy": "provider-default",
            "chunk_schema_version": "v1",
            "chunker_version": "chunker@1",
            "build_metadata": {
              "embedding_api_base": "http://profile-embed:8001/v1",
              "embedding_model_name": "Qwen/Qwen3-Embedding-8B",
              "embedding_api_key_env": "EMBEDDING_KEY",
              "enrichment_api_base": "http://profile-enrich:8002/v1",
              "enrichment_model_name": "chat",
              "enrichment_api_key_env": "ENRICHMENT_KEY",
              "collection_name": "ci__repo__oss-high__workspace"
            }
          }
        }
        """,
        semantic_default_profile="oss_high",
    )

    with (
        patch("mcp_server.setup.semantic_preflight.check_embedding_smoke") as check_embedding,
        patch("mcp_server.setup.semantic_preflight.check_enrichment_chat") as check_enrichment,
        patch("mcp_server.setup.semantic_preflight.check_qdrant") as check_qdrant_probe,
        patch("mcp_server.setup.semantic_preflight.check_qdrant_collection") as check_collection,
    ):
        check_embedding.return_value = _ready_check("embedding_vector")
        check_enrichment.return_value = _ready_check("enrichment_chat")
        check_qdrant_probe.return_value = _ready_check("qdrant")
        check_collection.return_value = _ready_check("qdrant_collection")

        report = run_semantic_preflight(settings=settings, strict=False)

    check_embedding.assert_called_once_with(
        base_url="http://profile-embed:8001/v1",
        model="Qwen/Qwen3-Embedding-8B",
        api_key_env="EMBEDDING_KEY",
        expected_dimension=4096,
        timeout_s=10.0,
    )
    check_enrichment.assert_called_once_with(
        base_url="http://profile-enrich:8002/v1",
        model="chat",
        api_key_env="ENRICHMENT_KEY",
        timeout_s=10.0,
        connection_error=None,
    )
    assert report.effective_config["embedding"]["base_url"] == "http://profile-embed:8001/v1"
    assert report.effective_config["enrichment"]["base_url"] == "http://profile-enrich:8002/v1"


def test_run_semantic_preflight_reports_redacted_config_only(monkeypatch):
    monkeypatch.setenv("EMBEDDING_KEY", "embed-secret")
    monkeypatch.setenv("ENRICHMENT_KEY", "enrich-secret")
    settings = _semantic_settings()

    with (
        patch("mcp_server.setup.semantic_preflight.check_embedding_smoke") as check_embedding,
        patch("mcp_server.setup.semantic_preflight.check_enrichment_chat") as check_enrichment,
        patch("mcp_server.setup.semantic_preflight.check_qdrant") as check_qdrant_probe,
        patch("mcp_server.setup.semantic_preflight.check_qdrant_collection") as check_collection,
    ):
        check_embedding.return_value = _ready_check("embedding_vector")
        check_enrichment.return_value = _ready_check("enrichment_chat")
        check_qdrant_probe.return_value = _ready_check("qdrant")
        check_collection.return_value = _ready_check("qdrant_collection")

        report = run_semantic_preflight(settings=settings, strict=False)

    assert report.effective_config["embedding"]["api_key_env"] == "EMBEDDING_KEY"
    assert report.effective_config["embedding"]["api_key_present"] is True
    assert report.effective_config["enrichment"]["api_key_env"] == "ENRICHMENT_KEY"
    assert report.effective_config["enrichment"]["api_key_present"] is True
    payload = str(report.to_dict())
    assert "embed-secret" not in payload
    assert "enrich-secret" not in payload


def test_run_semantic_preflight_effective_config_reports_configured_and_effective_enrichment_model(
    monkeypatch,
):
    monkeypatch.setenv("EMBEDDING_KEY", "embed-secret")
    monkeypatch.setenv("ENRICHMENT_KEY", "enrich-secret")
    settings = _semantic_settings()

    with (
        patch("mcp_server.setup.semantic_preflight.check_embedding_smoke") as check_embedding,
        patch("mcp_server.setup.semantic_preflight.check_qdrant") as check_qdrant_probe,
        patch("mcp_server.setup.semantic_preflight.check_qdrant_collection") as check_collection,
        patch("mcp_server.setup.semantic_preflight.check_enrichment_chat") as check_enrichment,
    ):
        check_embedding.return_value = _ready_check("embedding_vector")
        check_qdrant_probe.return_value = _ready_check("qdrant")
        check_collection.return_value = _ready_check("qdrant_collection")
        check_enrichment.return_value = SimpleNamespace(
            ok=True,
            name="enrichment_chat",
            message="ok",
            status=ServiceStatus.READY,
            details={
                "configured_model": "chat",
                "effective_model": "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit",
                "resolution_strategy": "single_served_model_for_chat_alias",
                "considered_model_ids": ["cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"],
                "models_probe_verified": True,
                "failure_class": None,
            },
            fixes=[],
        )

        report = run_semantic_preflight(settings=settings, strict=False)

    assert report.effective_config["enrichment"]["model"] == "chat"
    assert report.effective_config["enrichment"]["configured_model"] == "chat"
    assert (
        report.effective_config["enrichment"]["effective_model"]
        == "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"
    )
    assert (
        report.effective_config["enrichment"]["resolution_strategy"]
        == "single_served_model_for_chat_alias"
    )


def test_enrichment_chat_reports_missing_api_key_env(monkeypatch):
    """Your own server needs no key; a server not known to be yours still does."""
    monkeypatch.delenv("MISSING_CHAT_KEY", raising=False)
    result = check_enrichment_chat(
        base_url="https://enrich.example.com/v1",
        model="chat",
        api_key_env="MISSING_CHAT_KEY",
        timeout_s=0.1,
    )
    assert not result.ok and "Set MISSING_CHAT_KEY to " in result.message
    assert result.details["failure_class"] == "model_endpoint_refused"


@pytest.mark.parametrize("url", ["http://ai:8002/v1", "https://llm.example.com/v1"])
@pytest.mark.parametrize(
    "key, answered",
    [
        ("SECRET-KEY\n", False),
        ("SECRET\r\nKEY", False),
        ("SECRET-KEY\u2026", False),
        ("SECRET-KEY\x7f", False),
        ("SECRET-KEY ", False),
        ("SECRET-KEY\t", False),
        ("SECRET-KEY", True),
    ],
    ids=[
        "ends in a line break",
        "line break",
        "not ASCII",
        "control character",
        "ends in a space",
        "ends in a tab",
        "repeated",
    ],
)
def test_preflight_never_shows_a_key(monkeypatch, url, key, answered):
    """A key that cannot be sent is reported by its setting, and no result holds a key."""
    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    monkeypatch.setenv("PREFLIGHT_KEY", key)
    sent = []

    def answer(req, setting, **options):
        value = req.get_header("Authorization")
        if value != "Bearer SECRET-KEY":
            raise ValueError(f"Invalid header value {value.encode()!r}")
        sent.append(req.full_url)
        raise error.HTTPError(url, 401, "no", {}, io.BytesIO(f"bad key: {value}".encode()))

    monkeypatch.setattr(semantic_preflight, "open_request", answer)
    options = {"base_url": url, "model": "m", "api_key_env": "PREFLIGHT_KEY", "timeout_s": 1}
    chat = check_enrichment_chat(**options)
    vector = check_embedding_smoke(**options, expected_dimension=1)
    for result in (chat, vector):
        assert not result.ok
        assert "SECRET" not in repr(result) and "\\u2026" not in ascii(result)
        if answered:
            assert result.details["error"] == "bad key: Bearer [redacted]"
        else:
            assert result.message.startswith("Set PREFLIGHT_KEY to ")
            assert result.details["failure_class"] == "model_endpoint_refused"
    assert len(sent) == (3 if answered else 0)


@pytest.mark.parametrize("key", [" ", "x"], ids=["blank", "dummy"])
def test_preflight_keeps_the_answer_readable_with_a_dummy_key(monkeypatch, key):
    body = "The model `m` does not exist"

    def answer(req, setting, **options):
        raise error.HTTPError(req.full_url, 404, "no", {}, io.BytesIO(body.encode()))

    monkeypatch.setenv("PREFLIGHT_KEY", key)
    monkeypatch.setattr(semantic_preflight, "open_request", answer)
    options = {
        "base_url": "http://ai:8002/v1",
        "model": "m",
        "api_key_env": "PREFLIGHT_KEY",
        "timeout_s": 1,
    }
    chat = check_enrichment_chat(**options)
    assert chat.details["failure_class"] == "wrong_chat_model"
    assert chat.details["models_probe_failure"] == f"http_404:{body}"
    vector = check_embedding_smoke(**options, expected_dimension=1)
    assert chat.details["error"] == vector.details["error"] == body


def test_embedding_smoke_rejects_dimension_mismatch(monkeypatch):
    monkeypatch.setenv("EMBEDDING_KEY", "present")
    with patch(
        "mcp_server.setup.semantic_preflight._http_post_json",
        return_value={"data": [{"embedding": [0.0, 1.0, 2.0]}]},
    ):
        result = check_embedding_smoke(
            base_url="http://profile-embed:8001/v1",
            model="Qwen/Qwen3-Embedding-8B",
            api_key_env="EMBEDDING_KEY",
            expected_dimension=4096,
            timeout_s=0.1,
        )
    assert result.status == ServiceStatus.MISCONFIGURED
    assert result.details["failure_class"] == "embedding_dimension_mismatch"
    assert result.details["actual_dimension"] == 3


def test_enrichment_chat_rejects_wrong_chat_model(monkeypatch):
    monkeypatch.setenv("ENRICHMENT_KEY", "present")

    class _FakeHttpError(Exception):
        pass

    from urllib import error as urllib_error

    def _raise_http_error(*args, **kwargs):
        raise urllib_error.HTTPError(
            url="http://profile-enrich:8002/v1/chat/completions",
            code=400,
            msg="bad request",
            hdrs=None,
            fp=None,
        )

    with (
        # The model probe goes first. Leave it unverified without a real connection.
        patch(
            "mcp_server.setup.semantic_preflight._http_request_json",
            side_effect=OSError("offline model probe"),
        ),
        patch("mcp_server.setup.semantic_preflight._http_post_json", side_effect=_raise_http_error),
        patch(
            "mcp_server.setup.semantic_preflight._read_http_error",
            return_value=(400, '{"error":{"message":"model not found"}}'),
        ),
    ):
        result = check_enrichment_chat(
            base_url="http://profile-enrich:8002/v1",
            model="chat",
            api_key_env="ENRICHMENT_KEY",
            timeout_s=0.1,
        )
    assert result.status == ServiceStatus.MISCONFIGURED
    assert result.details["failure_class"] == "wrong_chat_model"


@pytest.mark.parametrize(
    "url,model,limit",
    [
        ("http://profile-enrich:8002/v1", "chat", "max_tokens"),
        ("https://api.openai.com/v1", "gpt-5.4-nano", "max_completion_tokens"),
    ],
)
def test_enrichment_chat_uses_configured_model_when_served(monkeypatch, url, model, limit):
    monkeypatch.setenv("ENRICHMENT_KEY", "present")
    seen_payload = {}

    def _fake_post(url, payload, *, timeout_s, headers=None, **_):
        del url, timeout_s, headers
        seen_payload.update(payload)
        return {"choices": [{"message": {"content": "ok"}}], "model": payload["model"]}

    with (
        patch(
            "mcp_server.setup.semantic_preflight._http_request_json",
            return_value={"data": [{"id": model}]},
        ),
        patch("mcp_server.setup.semantic_preflight._http_post_json", side_effect=_fake_post),
    ):
        result = check_enrichment_chat(
            base_url=url,
            model=model,
            api_key_env="ENRICHMENT_KEY",
            timeout_s=0.1,
        )

    assert result.status == ServiceStatus.READY
    assert seen_payload["model"] == model
    assert seen_payload[limit] == 1
    assert seen_payload.keys() & {"max_tokens", "max_completion_tokens"} == {limit}
    assert result.details["configured_model"] == model
    assert result.details["effective_model"] == model
    assert result.details["resolution_strategy"] == "configured_model_served"
    assert result.details["considered_model_ids"] == [model]


def test_enrichment_chat_resolves_default_chat_alias_to_single_served_model(monkeypatch):
    monkeypatch.setenv("ENRICHMENT_KEY", "present")
    seen_payload = {}
    served_model = "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"

    def _fake_post(url, payload, *, timeout_s, headers=None, **_):
        del url, timeout_s, headers
        seen_payload.update(payload)
        return {"choices": [{"message": {"content": "ok"}}], "model": payload["model"]}

    with (
        patch(
            "mcp_server.setup.semantic_preflight._http_request_json",
            return_value={"data": [{"id": served_model}]},
        ),
        patch("mcp_server.setup.semantic_preflight._http_post_json", side_effect=_fake_post),
    ):
        result = check_enrichment_chat(
            base_url="http://profile-enrich:8002/v1",
            model="chat",
            api_key_env="ENRICHMENT_KEY",
            timeout_s=0.1,
        )

    assert result.status == ServiceStatus.READY
    assert seen_payload["model"] == served_model
    assert result.details["configured_model"] == "chat"
    assert result.details["effective_model"] == served_model
    assert result.details["resolution_strategy"] == "single_served_model_for_chat_alias"
    assert result.details["considered_model_ids"] == [served_model]


def test_enrichment_chat_reports_wrong_model_after_compatibility_path_exhausted(monkeypatch):
    monkeypatch.setenv("ENRICHMENT_KEY", "present")

    from urllib import error as urllib_error

    def _raise_http_error(*args, **kwargs):
        raise urllib_error.HTTPError(
            url="http://profile-enrich:8002/v1/chat/completions",
            code=400,
            msg="bad request",
            hdrs=None,
            fp=None,
        )

    with (
        patch(
            "mcp_server.setup.semantic_preflight._http_request_json",
            return_value={"data": [{"id": "model-a"}, {"id": "model-b"}]},
        ),
        patch("mcp_server.setup.semantic_preflight._http_post_json", side_effect=_raise_http_error),
        patch(
            "mcp_server.setup.semantic_preflight._read_http_error",
            return_value=(400, '{"error":{"message":"model not found"}}'),
        ),
    ):
        result = check_enrichment_chat(
            base_url="http://profile-enrich:8002/v1",
            model="chat",
            api_key_env="ENRICHMENT_KEY",
            timeout_s=0.1,
        )

    assert result.status == ServiceStatus.MISCONFIGURED
    assert result.details["failure_class"] == "wrong_chat_model"
    assert result.details["configured_model"] == "chat"
    assert result.details["effective_model"] == "chat"
    assert result.details["resolution_strategy"] == "no_compatible_model_found"
    assert result.details["considered_model_ids"] == ["model-a", "model-b"]


def test_qdrant_collection_reports_missing_collection():
    from urllib import error as urllib_error

    def _raise_http_error(*args, **kwargs):
        raise urllib_error.HTTPError(
            url="http://localhost:6333/collections/ci__repo__oss-high__workspace",
            code=404,
            msg="not found",
            hdrs=None,
            fp=None,
        )

    with (
        patch("mcp_server.setup.semantic_preflight._http_get_json", side_effect=_raise_http_error),
        patch(
            "mcp_server.setup.semantic_preflight._read_http_error",
            return_value=(404, '{"status":"not found"}'),
        ),
    ):
        result = check_qdrant_collection(
            qdrant_url="http://localhost:6333",
            collection_name="ci__repo__oss-high__workspace",
            expected_dimension=4096,
            expected_distance="cosine",
            timeout_s=0.1,
        )
    assert result.status == ServiceStatus.MISCONFIGURED
    assert result.details["failure_class"] == "collection_missing"


def test_qdrant_collection_validates_dimension_and_distance_without_mutation():
    with patch(
        "mcp_server.setup.semantic_preflight._http_get_json",
        return_value={
            "result": {
                "config": {
                    "params": {
                        "vectors": {
                            "size": 4096,
                            "distance": "Cosine",
                        }
                    }
                }
            }
        },
    ) as http_get:
        result = check_qdrant_collection(
            qdrant_url="http://localhost:6333",
            collection_name="ci__repo__oss-high__workspace",
            expected_dimension=4096,
            expected_distance="cosine",
            timeout_s=0.1,
        )

    assert result.status == ServiceStatus.READY
    assert result.details["actual_dimension"] == 4096
    assert result.details["actual_distance_metric"] == "cosine"


def test_summarize_collection_bootstrap_reports_reused_for_ready_preflight():
    result = summarize_collection_bootstrap(
        {
            "can_write_semantic_vectors": True,
            "effective_config": {
                "selected_profile": "oss_high",
                "collection_name": "code_index__oss_high__v1",
                "normalized_collection_name": "code_index__oss_high__v1",
                "qdrant_url": "http://localhost:6333",
                "vector_dimension": 4096,
                "distance_metric": "cosine",
            },
        }
    )

    assert result.status == "reused"
    assert result.collection_name == "code_index__oss_high__v1"


def test_bootstrap_active_profile_collection_creates_missing_collection(monkeypatch):
    settings = _semantic_settings()

    monkeypatch.setattr(
        "mcp_server.setup.semantic_preflight.check_qdrant",
        lambda *args, **kwargs: _ready_check("qdrant"),
    )

    class _FakeQdrantClient:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    monkeypatch.setattr("qdrant_client.QdrantClient", _FakeQdrantClient)
    monkeypatch.setattr(
        "mcp_server.utils.semantic_indexer.ensure_qdrant_collection",
        lambda *args, **kwargs: SimpleNamespace(
            status="created",
            actual_dimension=4096,
            actual_distance_metric="cosine",
        ),
    )

    result = bootstrap_active_profile_collection(settings=settings, profile="oss_high")

    assert result.status == "created"
    assert result.profile_id == "oss_high"
    assert result.collection_name == "ci__repo__oss-high__workspace"


def test_bootstrap_active_profile_collection_preserves_shape_mismatch_blocker(monkeypatch):
    settings = _semantic_settings()

    monkeypatch.setattr(
        "mcp_server.setup.semantic_preflight.check_qdrant",
        lambda *args, **kwargs: _ready_check("qdrant"),
    )

    class _FakeQdrantClient:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    monkeypatch.setattr("qdrant_client.QdrantClient", _FakeQdrantClient)
    monkeypatch.setattr(
        "mcp_server.utils.semantic_indexer.ensure_qdrant_collection",
        lambda *args, **kwargs: SimpleNamespace(
            status="blocked",
            actual_dimension=1024,
            actual_distance_metric="dot",
        ),
    )

    result = bootstrap_active_profile_collection(settings=settings, profile="oss_high")

    assert result.status == "blocked"
    assert result.blocker["code"] == "collection_shape_mismatch"
    assert result.blocker["actual_dimension"] == 1024


def test_run_semantic_preflight_emits_structured_blocker_for_fail_closed_contract(monkeypatch):
    monkeypatch.setenv("EMBEDDING_KEY", "present")
    settings = _semantic_settings()

    with (
        patch("mcp_server.setup.semantic_preflight.check_enrichment_chat") as check_enrichment,
        patch("mcp_server.setup.semantic_preflight.check_embedding_smoke") as check_embedding,
        patch("mcp_server.setup.semantic_preflight.check_qdrant") as check_qdrant_probe,
        patch("mcp_server.setup.semantic_preflight.check_qdrant_collection") as check_collection,
    ):
        check_enrichment.return_value = _ready_check("enrichment_chat")
        check_qdrant_probe.return_value = _ready_check("qdrant")
        check_collection.return_value = _ready_check("qdrant_collection")
        check_embedding.return_value = SimpleNamespace(
            ok=False,
            name="embedding_vector",
            message="Embedding dimension mismatch: expected 4096, got 3",
            status=ServiceStatus.MISCONFIGURED,
            details={"failure_class": "embedding_dimension_mismatch"},
            fixes=["Repair embedding model"],
        )

        report = run_semantic_preflight(settings=settings, strict=True)

    assert report.overall_ready is False
    assert report.can_write_semantic_vectors is False
    assert report.blocker is not None
    assert report.blocker.code == "embedding_dimension_mismatch"
    assert report.blocker.can_write_semantic_vectors is False
    assert report.blocker.failing_checks[0]["name"] == "embedding_vector"
    assert "Strict semantic mode enabled" in " ".join(report.warnings)


@pytest.mark.parametrize(
    "payload",
    [
        [],
        None,
        "chat",
        1,
        {},
        {"data": None},
        {"data": {}},
        {"data": ["chat"]},
        {"data": [{}]},
        {"data": [{"id": "other"}, {}]},
        {"data": [None, {"id": "chat"}]},
    ],
)
def test_malformed_model_list_is_unverified(monkeypatch, payload):
    monkeypatch.setattr(semantic_preflight, "_http_request_json", lambda *a, **kw: payload)
    result = semantic_preflight.resolve_enrichment_model(
        base_url="http://127.0.0.1:9/v1", configured_model="chat", api_key_env="K", timeout_s=1
    )
    assert result.effective_model == "chat" and not result.models_probe_verified
    assert not result.available_models and result.probe_failure


@pytest.mark.parametrize("error", [http.client.IncompleteRead(b""), RecursionError("nested")])
def test_unreadable_model_list_is_unverified(monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(semantic_preflight, "_http_request_json", fail)
    result = semantic_preflight.resolve_enrichment_model(
        base_url="http://127.0.0.1:9/v1", configured_model="chat", api_key_env="K", timeout_s=1
    )
    assert not result.models_probe_verified and result.probe_failure


@pytest.mark.parametrize("revoke", ["before", "during_probe", None])
def test_enrichment_smoke_needs_egress_permission(monkeypatch, revoke):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "commercial")
    monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "1")
    sent = []

    def respond(url, *, method="GET", **kwargs):
        sent.append(method)
        if method == "GET":
            if revoke:
                monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
            return {"data": [{"id": "m"}]}
        return {"choices": [{}]}

    monkeypatch.setattr(semantic_preflight, "_http_request_json", respond)
    if revoke == "before":
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    result = check_enrichment_chat(
        base_url="https://api.openai.com/v1", model="m", api_key_env="OPENAI_API_KEY", timeout_s=1
    )
    assert sent == {"before": [], "during_probe": ["GET"], None: ["GET", "POST"]}[revoke]
    assert result.ok is (revoke is None)
    if revoke:
        assert result.details["failure_class"] == "deployment_policy"
    sent.clear()
    local = check_enrichment_chat(
        base_url="http://ai:8002/v1", model="m", api_key_env="OPENAI_API_KEY", timeout_s=1
    )
    assert local.ok and sent == ["GET", "POST"]


@pytest.mark.parametrize("api_key", ["offline", None])
@pytest.mark.parametrize("revoke", ["before", "during_probe", None])
def test_enrichment_smoke_needs_learned_model_permission(monkeypatch, revoke, api_key):
    """A private endpoint needs no key or egress permission, but lexical_only allows no model."""
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if api_key:
        monkeypatch.setenv("OPENAI_API_KEY", api_key)
    sent = []

    def respond(url, *, method="GET", **kwargs):
        sent.append(method)
        if method == "GET":
            if revoke:
                monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
            return {"data": [{"id": "m"}]}
        return {"choices": [{}]}

    monkeypatch.setattr(semantic_preflight, "_http_request_json", respond)
    if revoke == "before":
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
    result = check_enrichment_chat(
        base_url="http://ai:8002/v1", model="m", api_key_env="OPENAI_API_KEY", timeout_s=1
    )
    assert sent == {"before": [], "during_probe": ["GET"], None: ["GET", "POST"]}[revoke]
    assert result.ok is (revoke is None)
    if revoke:
        assert result.details["failure_class"] == "deployment_policy"
        assert "commercial" not in result.message


def test_denied_learned_models_never_probe_for_a_model(monkeypatch):
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
    monkeypatch.setattr(
        semantic_preflight, "_http_request_json", lambda *a, **kw: pytest.fail("Unexpected probe")
    )
    result = semantic_preflight.resolve_enrichment_model(
        base_url="http://ai:8002/v1", configured_model="chat", api_key_env="K", timeout_s=1
    )
    assert result.resolution_strategy == "deployment_policy" and result.probe_failure
    assert result.effective_model == "chat" and not result.models_probe_verified


@pytest.mark.parametrize(
    "url, key, profile, setting",
    [
        ("https://vllm.corp.example/v1", "vllm-local", None, "EMBEDDING_KEY"),
        ("https://api.openai.com/v1", "your-key", None, "EMBEDDING_KEY"),
        ("https://api.openai.com/v1", "offline", "fleet_local", "SEMANTIC_EMBEDDING_BASE_URL"),
        ("https://api.openai.com/v1", "offline", None, None),
        ("https://vllm.corp.example/v1", "vllm-local", "fleet_local", None),
        ("http://ai:8001/v1", "vllm-local", None, None),
    ],
)
def test_embedding_preflight_matches_what_the_indexer_accepts(
    monkeypatch, url, key, profile, setting
):
    from mcp_server.config.settings import ModelEndpointRefused
    from mcp_server.utils.embedding_providers import create_embedding_provider

    monkeypatch.setenv("EMBEDDING_KEY", key)
    if profile:
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", profile)
    sent = []

    def respond(*args, **kwargs):
        sent.append(True)
        return {"data": [{"embedding": [0.0]}]}

    monkeypatch.setattr(semantic_preflight, "_http_post_json", respond)
    result = check_embedding_smoke(
        base_url=url, model="m", api_key_env="EMBEDDING_KEY", expected_dimension=1, timeout_s=1
    )
    try:
        create_embedding_provider(
            "openai_compatible", "m", 1, api_key=key, base_url=url, api_key_env="EMBEDDING_KEY"
        )
        refusal = None
    except ModelEndpointRefused as exc:
        refusal = str(exc)

    assert result.ok is (refusal is None) is (setting is None)
    assert bool(sent) is result.ok
    if setting:
        assert result.message == refusal and refusal.startswith(f"Set {setting} to ")
        assert result.details["failure_class"] == "model_endpoint_refused"


def test_enrichment_preflight_refuses_a_placeholder_for_a_hosted_model(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("A refused endpoint must not be contacted")

    monkeypatch.setattr(semantic_preflight, "_http_request_json", unexpected)
    for key in ("", "local"):
        monkeypatch.setenv("ENRICHMENT_KEY", key)
        for url in ("https://api.openai.com/v1", "https://llm.example.com/v1"):
            result = check_enrichment_chat(
                base_url=url, model="m", api_key_env="ENRICHMENT_KEY", timeout_s=1
            )
            assert not result.ok and result.message.startswith("Set ENRICHMENT_KEY to ")
            assert result.details["failure_class"] == "model_endpoint_refused"


@pytest.mark.parametrize(
    "key, profile, ready",
    [
        ("offline", None, True),
        ("", None, False),
        ("your-key", None, False),
        ("offline", "fleet_local", False),
    ],
)
def test_voyage_preflight_matches_what_the_indexer_accepts(monkeypatch, key, profile, ready):
    monkeypatch.setenv("VOYAGE_API_KEY", key)
    if profile:
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", profile)
    result = semantic_preflight.check_voyage_key_present()
    assert result.ok is ready and (ready or result.message.startswith("Set "))


@pytest.mark.requires_network
@pytest.mark.parametrize("check", [check_embedding_smoke, check_enrichment_chat])
@pytest.mark.parametrize(
    "answer",
    [
        b"\x15\x03\x01\x00\x02\x02\x46",  # A TLS server that is asked for plain HTTP.
        b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{",
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]",
    ],
    ids=["not-http", "cut-off", "json-list"],
)
def test_an_unusable_answer_is_reported_and_not_raised(monkeypatch, check, answer):
    """The gateway runs these checks at startup and must start without the model server."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(65536)
            self.request.sendall(answer)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        more = {"expected_dimension": 4} if check is check_embedding_smoke else {}
        result = check(
            base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
            model="m",
            api_key_env="OPENAI_API_KEY",
            timeout_s=5,
            **more,
        )
        server.shutdown()
    assert result.status is ServiceStatus.UNREACHABLE


@pytest.mark.parametrize("check", [check_embedding_smoke, check_enrichment_chat])
@pytest.mark.parametrize("port", [":9", ""])
def test_an_unreachable_address_is_named_without_its_credentials(monkeypatch, check, port):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    def refuse(req, *args, **kwargs):
        if port:
            raise error.URLError("refused")
        raise http.client.InvalidURL("nonnumeric port: 'hidden@localhost'")

    monkeypatch.setattr(semantic_preflight, "open_request", refuse)
    more = {"expected_dimension": 4} if check is check_embedding_smoke else {}
    result = check(
        base_url=f"http://user:hidden@localhost{port}/v1?token=hidden",
        model="m",
        api_key_env="OPENAI_API_KEY",
        timeout_s=1,
        **more,
    )
    assert result.status is ServiceStatus.UNREACHABLE
    assert f"http://localhost{port}/v1" in result.message
    assert "hidden" not in result.message + result.details["error"]


@pytest.mark.parametrize("check", [check_embedding_smoke, check_enrichment_chat])
@pytest.mark.parametrize(
    "base_url",
    [
        "http://user:hid/den@localhost:9/v1",
        "http://user:hid?den@localhost:9/v1",
        "http://user:hid#den@localhost:9/v1",
        "//user:hidden@localhost:9/v1",
    ],
)
def test_a_malformed_address_does_not_show_its_credentials(monkeypatch, check, base_url):
    """No connection is made: urllib refuses each of these addresses."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    more = {"expected_dimension": 4} if check is check_embedding_smoke else {}
    result = check(base_url=base_url, model="m", api_key_env="OPENAI_API_KEY", timeout_s=1, **more)
    assert result.ok is False
    assert "hid" not in f"{result.message} {result.details.get('error', '')} {result.fixes}"


_CREDENTIALS = [
    ("http://user:hidden@localhost:9/v1?token=hidden", "http://localhost:9/v1"),
    ("http://hid/den@localhost:9/v1", HIDDEN_ADDRESS),
    ("http://user:hid/den@localhost:9/v1", HIDDEN_ADDRESS),
    ("http://hid#den@localhost:9/v1", HIDDEN_ADDRESS),
]


@pytest.mark.parametrize(
    "url, shown",
    [
        *_CREDENTIALS,
        ("http://user:hid@den@[::1]:9/v1", "http://[::1]:9/v1"),
        ("http://user:hid/den", HIDDEN_ADDRESS),
        ("user:hidden@localhost:9", HIDDEN_ADDRESS),
        ("localhost:6333", "localhost:6333"),
        ("http://ai:8002/v1/", "http://ai:8002/v1/"),
        ("", ""),
    ],
)
def test_an_address_is_shown_without_its_credentials(url, shown):
    assert shown_address(url) == shown


@pytest.mark.parametrize("url, shown", _CREDENTIALS)
def test_a_full_report_names_addresses_without_credentials(monkeypatch, url, shown):
    monkeypatch.delenv("SEMANTIC_PROFILES_JSON", raising=False)
    monkeypatch.setenv("QDRANT_URL", url)

    def refuse(req, *args, **kwargs):
        raise error.URLError("refused")

    monkeypatch.setattr(semantic_preflight, "open_request", refuse)
    settings = _semantic_settings()
    raw = settings.semantic_profiles_json
    for address in ("http://profile-embed:8001/v1", "http://profile-enrich:8002/v1"):
        raw = raw.replace(address, url)
    settings.semantic_profiles_json = raw

    report = run_semantic_preflight(settings=settings).to_dict()
    bootstrap = bootstrap_active_profile_collection(settings=settings).to_dict()
    text = f"{report} {bootstrap}"
    assert "hid/" not in text and "hid#" not in text and "hidden" not in text and "den@" not in text
    config = report["effective_config"]
    assert config["qdrant_url"] == bootstrap["qdrant_url"] == shown
    assert config["embedding"]["base_url"] == config["enrichment"]["base_url"] == shown


@pytest.mark.parametrize("url", ["http://qdrant.test:6333/ ", " http://qdrant.test:6333\n"])
def test_spaces_around_the_qdrant_address_do_not_reach_the_probe(monkeypatch, url):
    monkeypatch.setenv("QDRANT_URL", url)
    asked = []

    def refuse(req, setting, **_kwargs):
        if setting == "QDRANT_URL":
            asked.append(req.full_url)
        raise error.URLError("refused")

    monkeypatch.setattr(semantic_preflight, "open_request", refuse)
    settings = _semantic_settings()
    run_semantic_preflight(settings=settings)
    bootstrap_active_profile_collection(settings=settings)
    assert len(asked) >= 2
    assert {address.partition("/collections")[0] for address in asked} == {
        "http://qdrant.test:6333"
    }


@pytest.mark.parametrize("rest", ["hid/den@localhost", "hid\u2100den@localhost"])
def test_an_unreadable_address_in_a_profile_is_reported_without_its_text(rest):
    settings = _semantic_settings()
    settings.semantic_profiles_json = settings.semantic_profiles_json.replace(
        '"enrichment_model_name"',
        f'"enrichment_base_url": "http://user:{rest}:9/v1", "enrichment_model_name"',
    )
    result = semantic_preflight.check_profile_registry(settings)
    assert not result.ok and "address cannot be read" in result.message
    assert "hid" not in repr(result) and "localhost" not in repr(result)


@pytest.mark.parametrize("check", [check_embedding_smoke, check_enrichment_chat])
def test_a_refusal_does_not_take_credentials_for_a_host(monkeypatch, check):
    monkeypatch.delenv("PREFLIGHT_KEY", raising=False)
    more = {"expected_dimension": 4} if check is check_embedding_smoke else {}
    options = {"model": "m", "api_key_env": "PREFLIGHT_KEY", "timeout_s": 1, **more}
    result = check(base_url="https://hid.den/x@llm.example.com/v1", **options)
    assert "the configured host is not known to be private" in result.message
    assert "hid.den" not in repr(result)
    result = check(base_url="https://user:hid.den@llm.example.com/v1", **options)
    assert "llm.example.com is not known to be private" in result.message
    assert "hid.den" not in repr(result)


def _check_collection(url, timeout_s=5):
    return check_qdrant_collection(
        qdrant_url=url,
        collection_name="code",
        expected_dimension=4,
        expected_distance="cosine",
        timeout_s=timeout_s,
    )


@pytest.mark.requires_network
@pytest.mark.parametrize("check", [check_qdrant, check_openai_compatible, _check_collection])
@pytest.mark.parametrize(
    "body",
    [None, "[]", "{", '{"result": [1], "data": 5}', '{"result": {"collections": 5, "config": 5}}'],
)
def test_other_probes_report_an_unusable_answer_too(check, body):
    """As above, for the checks of the vector store and of a model list. None may raise."""
    head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body or '')}\r\n\r\n"
    answer = b"\x15\x03\x01\x00\x02\x02\x46" if body is None else (head + body).encode()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(65536)
            self.request.sendall(answer)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        result = check(f"http://127.0.0.1:{server.server_address[1]}", timeout_s=5)
        server.shutdown()
    if not (body or "").startswith('{"'):
        assert result.status is ServiceStatus.UNREACHABLE
    elif check is _check_collection:
        assert result.details["failure_class"] == "collection_shape_mismatch"


@pytest.mark.parametrize("check", [check_qdrant, _check_collection])
@pytest.mark.parametrize("key", ["SECRET\nKEY", "SECRET-KEY\u2026", "SECRET-KEY"])
def test_qdrant_checks_never_show_a_key(monkeypatch, check, key):
    monkeypatch.setenv("QDRANT_API_KEY", key)

    def answer(req, setting, **options):
        value = req.get_header("Api-key")
        if value != "SECRET-KEY":
            raise ValueError(f"Invalid header value {value.encode()!r}")
        raise error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(f"bad: {value}".encode()))

    monkeypatch.setattr(semantic_preflight, "open_request", answer)
    result = check("http://qdrant.test:6333", timeout_s=1)
    assert not result.ok and "SECRET" not in repr(result)
    if key == "SECRET-KEY":
        assert result.details["error"] == "bad: [redacted]"
    else:
        assert result.message.startswith("Set QDRANT_API_KEY to the key alone")


@pytest.mark.parametrize("variable", ["VOYAGE_API_KEY", "VOYAGE_API_KEY_PATH"])
def test_a_voyage_key_that_cannot_be_sent_is_not_configured(monkeypatch, tmp_path, variable):
    def set_key(key):
        if variable == "VOYAGE_API_KEY_PATH":
            path = tmp_path / "key"
            path.write_text(key)
            key = str(path)
        monkeypatch.setenv(variable, key)
        return semantic_preflight.check_voyage_key_present()

    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    result = set_key("SECRET\nKEY")
    assert not result.ok and result.message.startswith(f"Set {variable} to the key alone")
    assert "SECRET" not in repr(result)
    # Surrounding white space is no part of a key, and is not sent.
    assert set_key("SECRET-KEY\n").ok and voyage_api_key() == "SECRET-KEY"


@pytest.mark.parametrize(
    "pasted", ["sk-proj-SECRET", "SECRETAAAA0000", "AKIAEXAMPLE00000", "gsk_secret_key"]
)
def test_a_key_in_the_place_of_a_variable_name_is_not_shown(monkeypatch, pasted):
    options = {"model": "m", "api_key_env": pasted, "timeout_s": 1}
    monkeypatch.setattr(semantic_preflight, "open_request", Mock(side_effect=OSError("away")))
    for url in ("https://llm.example.com/v1", "https://api.openai.com/v1", "http://ai:8002/v1"):
        chat = check_enrichment_chat(base_url=url, **options)
        vector = check_embedding_smoke(base_url=url, expected_dimension=4, **options)
        for result in (chat, vector):
            assert not result.ok and pasted not in repr(result)
            assert url.startswith("http:") or result.message.startswith(
                "Set the profile's api_key_env to the name of a key variable"
            )
    settings = _semantic_settings()
    for name in ("EMBEDDING_KEY", "ENRICHMENT_KEY"):
        settings.semantic_profiles_json = settings.semantic_profiles_json.replace(name, pasted)
    assert pasted not in str(run_semantic_preflight(settings=settings).to_dict())


@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "HF_TOKEN", "CUSTOM"])
def test_the_name_of_a_key_variable_is_still_shown(monkeypatch, name):
    monkeypatch.setenv("CUSTOM", " ")  # Any name of a variable that is set.
    result = check_enrichment_chat(
        base_url="https://llm.example.com/v1", model="m", api_key_env=name, timeout_s=1
    )
    assert result.message.startswith(f"Set {name} to ")
    assert result.details["api_key_env"] == name


@pytest.mark.parametrize(
    "url, key",
    [("http://ai:8002/v1", "SECRET\nKEY"), ("http://hid/den@ai:8002/v1", "SECRET-KEY")],
)
def test_a_failed_model_probe_shows_neither_key_nor_address(monkeypatch, url, key):
    """No connection is made: http.client refuses the key, and urllib the address."""
    monkeypatch.setenv("PREFLIGHT_KEY", key)
    monkeypatch.setattr("socket.create_connection", Mock(side_effect=OSError("no server")))
    result = semantic_preflight.resolve_enrichment_model(
        base_url=url, configured_model="chat", api_key_env="PREFLIGHT_KEY", timeout_s=1
    )
    assert not result.models_probe_verified and result.probe_failure
    assert "SECRET" not in result.probe_failure and "hid" not in result.probe_failure


@pytest.mark.parametrize("key, present", [(None, False), ("", False), (" \n", False), ("k", True)])
def test_a_blank_key_is_reported_as_missing(monkeypatch, key, present):
    monkeypatch.setattr(semantic_preflight, "open_request", Mock(side_effect=OSError("away")))
    for name in ("EMBEDDING_KEY", "ENRICHMENT_KEY"):
        monkeypatch.setenv(name, key) if key is not None else monkeypatch.delenv(name, False)
    config = run_semantic_preflight(settings=_semantic_settings()).effective_config
    assert config["embedding"]["api_key_present"] is present
    assert config["enrichment"]["api_key_present"] is present


def _same_address(settings):
    settings.semantic_profiles_json = settings.semantic_profiles_json.replace(
        "http://profile-enrich:8002/v1", "http://profile-embed:8001/chat/v1"
    )
    return settings


@pytest.mark.parametrize("same", [True, False])
def test_an_address_is_not_tried_again_after_a_failed_connection(monkeypatch, same):
    """A host that drops packets costs the whole time limit on each try."""
    tried = []

    def refuse(req, setting, **options):
        tried.append(req.full_url)
        raise error.URLError("timed out")

    monkeypatch.setattr(semantic_preflight, "open_request", refuse)
    settings = _same_address(_semantic_settings()) if same else _semantic_settings()
    report = run_semantic_preflight(settings=settings)
    models = [url for url in tried if "profile-" in url]
    assert models == ["http://profile-embed:8001/v1/embeddings"] + (
        [] if same else ["http://profile-enrich:8002/v1/models"]
    )
    assert report.enrichment.status is ServiceStatus.UNREACHABLE
    assert report.enrichment.message.endswith("timed out>")
    assert report.enrichment.details["failure_class"] == "enrichment_endpoint_unreachable"


def test_a_server_that_answered_is_still_asked_for_a_chat(monkeypatch):
    """Only a failed connection ends the checks. A server may have no model list."""
    tried = []

    def answer(req, setting, **options):
        tried.append(req.full_url.rpartition(":")[2])
        if "/chat/v1/chat" in req.full_url:
            return io.BytesIO(b'{"choices": [1]}')
        raise TimeoutError("timed out")

    monkeypatch.setattr(semantic_preflight, "open_request", answer)
    report = run_semantic_preflight(settings=_same_address(_semantic_settings()))
    assert tried[:3] == [
        "8001/v1/embeddings",
        "8001/chat/v1/models",
        "8001/chat/v1/chat/completions",
    ]
    assert report.enrichment.ok and not report.embedding.ok


def test_a_repeated_preflight_asks_only_qdrant(monkeypatch):
    tried = []

    def refuse(req, setting, **options):
        tried.append(setting)
        raise error.URLError("refused")

    monkeypatch.setattr(semantic_preflight, "open_request", refuse)
    settings = _semantic_settings()
    first = run_semantic_preflight(settings=settings)
    tried.clear()
    second = run_semantic_preflight(settings=settings, previous=first)
    assert tried == ["QDRANT_URL"]
    assert second.to_dict() == first.to_dict()


@pytest.mark.requires_network
@pytest.mark.parametrize("status", ["200 OK", "500 Broken"])
def test_an_answer_that_does_not_end_is_given_up(status):
    """The connection's limit applies to each wait, so it never ends this one."""
    stop = threading.Event()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(65536)
            self.request.sendall(f"HTTP/1.1 {status}\r\n\r\n".encode())
            try:
                while not stop.wait(0.05):
                    self.request.sendall(b" ")
            except OSError:
                pass

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        timer = threading.Timer(8, stop.set)  # Ends the test if the check does not.
        timer.start()
        result = check_qdrant(f"http://127.0.0.1:{server.server_address[1]}", timeout_s=0.5)
        timer.cancel()
        in_time = not stop.is_set()
        stop.set()
        server.shutdown()
    assert in_time and result.status is ServiceStatus.UNREACHABLE
