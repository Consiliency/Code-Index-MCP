"""Tests for Docker-based Qdrant autostart."""

import io
from pathlib import Path
from urllib import error

import pytest

from mcp_server.config.settings import Settings
from mcp_server.setup import qdrant_autostart, semantic_preflight
from mcp_server.setup.qdrant_autostart import QdrantStartResult, ensure_qdrant_running


def test_ensure_qdrant_running_reports_missing_docker(monkeypatch, tmp_path: Path):
    settings = Settings(
        qdrant_host="127.0.0.1",
        qdrant_port=65530,
        qdrant_compose_file=str(tmp_path / "docker-compose.qdrant.yml"),
        semantic_preflight_timeout_seconds=1,
    )
    (tmp_path / "docker-compose.qdrant.yml").write_text("services: {}", encoding="utf-8")

    monkeypatch.setenv("QDRANT_API_KEY", "synthetic-key")
    monkeypatch.setattr("mcp_server.setup.qdrant_autostart.is_docker_available", lambda: False)

    result = ensure_qdrant_running(settings)
    assert result.started is False
    assert "Docker is not available" in result.message


def test_ensure_qdrant_running_reports_missing_compose_file(monkeypatch):
    settings = Settings(
        qdrant_host="127.0.0.1",
        qdrant_port=65530,
        qdrant_compose_file="/nonexistent/compose.yml",
        semantic_preflight_timeout_seconds=1,
    )

    monkeypatch.setenv("QDRANT_API_KEY", "synthetic-key")
    monkeypatch.setattr("mcp_server.setup.qdrant_autostart.is_docker_available", lambda: True)

    result = ensure_qdrant_running(settings)
    assert result.started is False
    assert "compose file not found" in result.message


@pytest.mark.parametrize(
    ("key", "answer", "starts", "message"),
    [
        (None, None, False, "QDRANT_API_KEY"),
        ("  ", None, False, "QDRANT_API_KEY"),
        ("synthetic\nkey", None, False, "QDRANT_API_KEY"),
        ("synthetic-key", 401, False, "HTTP 401"),
        ("synthetic-key", 403, False, "HTTP 403"),
        ("synthetic-key", 503, True, "timed out"),
        ("synthetic-key", None, True, "timed out"),
    ],
)
def test_autostart_starts_a_container_only_where_one_can_help(
    monkeypatch, tmp_path: Path, key, answer, starts, message
):
    compose_file = tmp_path / "docker-compose.qdrant.yml"
    compose_file.write_text("services: {}", encoding="utf-8")
    monkeypatch.delenv("QDRANT_REQUIRE_API_KEY", raising=False)
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("QDRANT_API_KEY", key)

    def get_json(url, **kwargs):
        if answer is None:
            raise error.URLError(ConnectionRefusedError())
        raise error.HTTPError(url, answer, "refused", {}, io.BytesIO(b"{}"))

    started = []

    def start(path):
        started.append(path)
        return QdrantStartResult(True, False, True, ["docker"], "Qdrant container started")

    monkeypatch.setattr(semantic_preflight, "_http_get_json", get_json)
    monkeypatch.setattr(qdrant_autostart, "is_docker_available", lambda: True)
    monkeypatch.setattr(qdrant_autostart, "start_qdrant_via_compose", start)
    monkeypatch.setattr(qdrant_autostart, "wait_for_qdrant_ready", lambda *a, **k: False)

    result = ensure_qdrant_running(Settings(qdrant_compose_file=str(compose_file)))

    assert started == ([compose_file] if starts else [])
    assert (result.started, result.attempted) == (False, starts)
    assert message in result.message
    assert "synthetic" not in result.message
