"""Tests for SecretRedactionResponseMiddleware (SL-4.1 / SL-4.3) and error text redaction."""

import asyncio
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
