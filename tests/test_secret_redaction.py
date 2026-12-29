"""Tests for SecretRedactionResponseMiddleware (SL-4.1 / SL-4.3) and error text redaction."""

import asyncio
import json
import logging
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse, Response


def _make_app_with_redaction():
    from mcp_server.security.security_middleware import SecretRedactionResponseMiddleware

    app = FastAPI()
    app.add_middleware(SecretRedactionResponseMiddleware)

    @app.get("/ok")
    async def ok_endpoint():
        return {"message": "Bearer abc123 is your token"}

    @app.get("/bad")
    async def bad_endpoint():
        return Response(
            content='{"detail": "Bearer abc123 rejected"}',
            status_code=400,
            media_type="application/json",
        )

    @app.get("/server-error")
    async def server_error():
        return Response(
            content='{"error": "JWT_SECRET_KEY=supersecret exposed"}',
            status_code=500,
            media_type="application/json",
        )

    @app.get("/github-token-leak")
    async def github_token():
        return Response(
            content='{"msg": "GITHUB_TOKEN=ghp_abc12345 was used"}',
            status_code=403,
            media_type="application/json",
        )

    @app.get("/mcp-client-secret-leak")
    async def mcp_client_secret():
        return Response(
            content='{"msg": "MCP_CLIENT_SECRET=stdiosecret was used"}',
            status_code=401,
            media_type="application/json",
        )

    return app


def test_4xx_bearer_token_redacted():
    """Bearer tokens in 4xx responses must be redacted."""
    client = TestClient(_make_app_with_redaction(), raise_server_exceptions=False)
    resp = client.get("/bad")
    assert resp.status_code == 400
    body = resp.text
    assert "abc123" not in body
    assert "Bearer [REDACTED]" in body


def test_5xx_jwt_secret_redacted():
    """JWT_SECRET_KEY value in 5xx responses must be redacted."""
    client = TestClient(_make_app_with_redaction(), raise_server_exceptions=False)
    resp = client.get("/server-error")
    assert resp.status_code == 500
    body = resp.text
    assert "supersecret" not in body
    assert "JWT_SECRET_KEY=[REDACTED]" in body


def test_4xx_github_token_redacted():
    """GITHUB_TOKEN value in 4xx responses must be redacted."""
    client = TestClient(_make_app_with_redaction(), raise_server_exceptions=False)
    resp = client.get("/github-token-leak")
    assert resp.status_code == 403
    body = resp.text
    assert "ghp_abc12345" not in body
    assert "GITHUB_TOKEN=[REDACTED]" in body


def test_4xx_mcp_client_secret_redacted():
    """MCP_CLIENT_SECRET value in 4xx responses must be redacted."""
    client = TestClient(_make_app_with_redaction(), raise_server_exceptions=False)
    resp = client.get("/mcp-client-secret-leak")
    assert resp.status_code == 401
    body = resp.text
    assert "stdiosecret" not in body
    assert "MCP_CLIENT_SECRET=[REDACTED]" in body


def test_2xx_body_untouched():
    """2xx responses must not be modified."""
    client = TestClient(_make_app_with_redaction(), raise_server_exceptions=False)
    resp = client.get("/ok")
    assert resp.status_code == 200
    body = resp.text
    assert "Bearer abc123 is your token" in body


PROVIDER_ERROR = (
    '{"api_key": "private one"} Authorization: Basic private-two ghp_private0three0private0 '
    "https://user:private-four@host password='private five'"
)


class _FailingReranker:
    """Fails in each of the ways a caller has to handle."""

    def __init__(self, stage):
        self.stage = stage

    async def initialize(self, _config):
        failed = self.stage == "initialize"
        return SimpleNamespace(is_success=not failed, error=PROVIDER_ERROR if failed else None)

    async def rerank(self, *_args):
        if self.stage == "raise":
            raise RuntimeError(PROVIDER_ERROR)
        return SimpleNamespace(is_success=False, data=None, error=PROVIDER_ERROR)


@pytest.mark.parametrize("stage", ["initialize", "raise", "result"])
def test_search_over_repositories_redacts_reranker_errors(stage, caplog):
    from mcp_server.dispatcher.cross_repo_coordinator import (
        CrossRepositoryCoordinator,
        SearchContext,
    )
    from mcp_server.storage.multi_repo_manager import MultiRepositoryManager

    manager = Mock(spec=MultiRepositoryManager)
    manager.list_repositories.return_value = []
    coordinator = CrossRepositoryCoordinator(manager, reranker=_FailingReranker(stage))
    results = [SimpleNamespace(content={"file": "a.py", "symbol": "a"}, score=1.0)]
    with caplog.at_level(logging.DEBUG):
        asyncio.run(
            coordinator._rerank_results(results, SearchContext(query="q", search_type="code"))
        )
    error = coordinator.last_rerank_diagnostics.error
    assert "[REDACTED]" in error
    assert "private" not in error + caplog.text


def test_reranker_and_vector_store_errors_are_redacted(caplog):
    from mcp_server.indexer.reranker import _redact_error
    from mcp_server.utils.semantic_indexer import SemanticIndexer

    assert "private" not in _redact_error(RuntimeError(PROVIDER_ERROR))

    indexer = SemanticIndexer.__new__(SemanticIndexer)
    indexer.collection, indexer._qdrant_available = "c", True
    indexer.qdrant = Mock()
    indexer.qdrant.get_collections.side_effect = RuntimeError(PROVIDER_ERROR)
    assert indexer.validate_connection() is False
    assert "[REDACTED]" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize(
    "text, shown",
    [
        ("QDRANT_REQUIRE_API_KEY=false next", "QDRANT_REQUIRE_[REDACTED] next"),
        ('token=private"private next', "[REDACTED] next"),
        ('secret="true"', "[REDACTED]"),
        ("token=bearer private/private", "[REDACTED]"),
        ("secret://:Bearer private next", "[REDACTED] next"),
        ("password:api_key= private next", "[REDACTED] next"),
        ("sk-abcdefgh12.private next", "[REDACTED] next"),
        ("SK-PRIVATE1 and sk-ab.private", "[REDACTED] and [REDACTED]"),
        ("the token is wrong", None),
    ],
)
def test_strict_redaction_hides_what_is_attached_to_a_name(text, shown):
    from mcp_server.core.redaction import redact_secrets

    assert redact_secrets(text, strict=True) == (shown or text)
    assert redact_secrets(None, strict=True) is None


def test_redaction_can_be_imported_from_anywhere():
    code = (
        "import sys, mcp_server.core.redaction\n"
        "heavy = ('dispatcher', 'indexer', 'storage', 'utils', 'indexing')\n"
        "print([name for name in heavy if f'mcp_server.{name}' in sys.modules])"
    )
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert run.stdout.strip() == "[]"


def _error_answer(content, media_type="application/json"):
    from mcp_server.security.security_middleware import SecretRedactionResponseMiddleware

    app = FastAPI()
    app.add_middleware(SecretRedactionResponseMiddleware)
    app.add_api_route("/", lambda: Response(content, status_code=503, media_type=media_type))
    return TestClient(app).get("/")


def test_error_answers_are_redacted_and_stay_json():
    answer = {
        "detail": [
            PROVIDER_ERROR,
            "Bearer private-six\nBearer private next",
            {"api_key": "private seven"},
        ],
        "log": "-----BEGIN PRIVATE KEY-----\nprivate",
        "advice": "GITHUB_TOKEN='private eight' and QDRANT_REQUIRE_API_KEY=false",
        "lone": "\ud800",
        "total_tokens": 512,
        "after": "kept",
    }
    shown = _error_answer(json.dumps(answer)).json()
    assert "private" not in json.dumps(shown)
    assert shown["detail"][1:] == ["Bearer [REDACTED] next", {"api_key": "[REDACTED]"}]
    assert shown["advice"] == "GITHUB_TOKEN=[REDACTED] and QDRANT_REQUIRE_API_KEY=false"
    assert (shown["lone"], shown["total_tokens"], shown["after"]) == ("\ud800", 512, "kept")


def test_error_answers_without_credentials_and_plain_text():
    content = '{ "detail": "Unexpected token: \'}\'",  "n": 1.50 }'
    assert _error_answer(content).text == content
    assert "private" not in _error_answer(PROVIDER_ERROR, "text/plain").text


def _fail(*_args, **_kwargs):
    raise RuntimeError(PROVIDER_ERROR)


def test_cache_and_discovery_errors_are_redacted(monkeypatch, caplog, tmp_path):
    from mcp_server.cache.backends import RedisCacheBackend
    from mcp_server.cache.cache_manager import CacheConfig, CacheManager
    from mcp_server.utils import semantic_discovery

    # Without a client, because the redis package is optional.
    backend = RedisCacheBackend.__new__(RedisCacheBackend)
    backend.prefix, backend._hits, backend._misses = "", 0, 0
    failing = Mock(get=_fail, info=_fail, keys=_fail)

    async def connection():
        return failing

    monkeypatch.setattr(backend, "_get_redis", connection)
    manager = CacheManager(CacheConfig())
    manager._backend = Mock(get=_fail)

    async def use():
        await backend.get("k")
        return await backend.get_stats(), await manager.get("k")

    stats, _missing = asyncio.run(use())
    monkeypatch.setattr(semantic_discovery, "QdrantClient", _fail)
    discovery = semantic_discovery.SemanticDatabaseDiscovery(tmp_path, qdrant_paths=[])
    assert discovery._get_client(str(tmp_path)) is None
    for message in ("Redis get error", "Redis stats error", "Cache get error", "Failed to connect"):
        assert message in caplog.text
    assert "private" not in caplog.text + str(stats)


def test_github_command_errors_are_redacted(monkeypatch):
    from mcp_server.artifacts.providers import github_actions
    from mcp_server.indexing import github_issues

    failed = SimpleNamespace(returncode=1, stdout="", stderr=f"HTTP 403 {PROVIDER_ERROR}")
    # Both modules use the same ``subprocess`` module.
    monkeypatch.setattr(github_issues.subprocess, "run", lambda *_a, **_k: failed)
    monkeypatch.setattr(
        github_issues,
        "get_command_availability",
        lambda _name: SimpleNamespace(available=True, remediation="", resolved_path="gh"),
    )
    options = github_issues.GitHubIssueFetchOptions(repo="owner/repo")
    for call in (
        lambda: github_issues.fetch_github_issues(options),
        lambda: github_actions.delete_releases_older_than("owner/repo", keep_latest_n=1),
    ):
        with pytest.raises(Exception, match="HTTP 403") as error:
            call()
        assert "[REDACTED]" in str(error.value)
        assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "content, shown",
    [
        # The word Bearer stays readable, whatever announces the value.
        ('{"query": "Bearer private"}', {"query": "Bearer [REDACTED]"}),
        ('{"authorization": "Bearer private private"}', {"authorization": "Bearer [REDACTED]"}),
        ('{"d": "Authorization: Bearer private no"}', {"d": "Authorization: Bearer [REDACTED] no"}),
        ('{"d": "password=\'Bearer private x\' no"}', {"d": "password='[REDACTED]' no"}),
        ('{"d": "password=x\\t&private"}', {"d": "[REDACTED]"}),
        (
            '{"password": 1234, "total_tokens": 512}',
            {"password": "[REDACTED]", "total_tokens": 512},
        ),
        ('{"token": true, "secret": "false"}', {"token": True, "secret": "false"}),
        ('{"?key=private": "token=x\\t&private"}', {"?key=[REDACTED]": "[REDACTED]"}),
        ('{"token=\'\'\'": "token=x\\t&private"}', {"token='''": "[REDACTED]"}),
        ('{"d": "x Authorization: Own private private", "n": 1}', {"d": "x [REDACTED]", "n": 1}),
        ('{"Authorization:": "private"}', {"Authorization:": "[REDACTED]"}),
        ('{"Authorization=": "private"}', {"Authorization=": "[REDACTED]"}),
        ('{"Authorization: token": "private"}', {"[REDACTED]": "[REDACTED]"}),
        ("{\"'Authorization', 'secret\": 1234}", {"'Authorization', '[REDACTED]": "[REDACTED]"}),
        ('{"d": "private Authorization:Authorization=\\""}', {"d": "[REDACTED]"}),
        ('{"Authorization:": "false", "n": "x"}', {"Authorization:": "false", "n": "x"}),
        # The same name twice: only the last value is an answer.
        ('{"d": "Bearer private", "d": "x"}', {"d": "x"}),
        ('[{"a": {"d": "Bearer private", "d": "x"}}]', [{"a": {"d": "x"}}]),
        ('{"advice": "GITHUB_TOKEN=private"}', {"advice": "GITHUB_TOKEN=[REDACTED]"}),
    ],
)
def test_error_answers_show_names_but_no_values(content, shown):
    answer = _error_answer(content)
    assert "private" not in answer.text
    assert answer.json() == shown


def test_plugin_errors_are_redacted(caplog):
    from mcp_server.plugin_base_enhanced import PluginWithSemanticSearch

    plugin = Mock(_enable_semantic=True, _semantic_indexer=Mock(search=_fail, index_symbol=_fail))
    symbols = [{"symbol": "f", "kind": "function", "line": 1}]
    PluginWithSemanticSearch.index_with_embeddings(plugin, "a.py", "def f(): ...", symbols)
    assert PluginWithSemanticSearch.semantic_search(plugin, "query") == []
    assert "Failed to create embeddings for a.py: " in caplog.text
    assert "Semantic search failed: " in caplog.text
    assert "private" not in caplog.text
