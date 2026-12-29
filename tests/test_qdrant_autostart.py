"""Tests for Docker-based Qdrant autostart."""

import io
from pathlib import Path
from urllib import error

import pytest
import yaml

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


_ROOT = Path(__file__).resolve().parents[1]
_PRODUCTION = "docker/compose/production/docker-compose.production.yml"
_PUBLIC_PORTS = {_PRODUCTION: ["80:80", "443:443", "8000:8000"]}
_COMPOSE_FILES = sorted(
    str(path.relative_to(_ROOT))
    for path in [*_ROOT.glob("docker-compose*.yml"), *(_ROOT / "docker").rglob("*compose*.yml")]
)


@pytest.mark.parametrize("name", _COMPOSE_FILES)
def test_compose_publishes_only_the_named_ports_to_the_network(name):
    assert _PRODUCTION in _COMPOSE_FILES
    services = yaml.safe_load((_ROOT / name).read_text())["services"]
    ports = [str(port) for service in services.values() for port in service.get("ports", [])]
    public = [port for port in ports if not port.startswith("127.0.0.1:")]
    assert sorted(public) == sorted(_PUBLIC_PORTS.get(name, []))


@pytest.mark.parametrize(
    "name", [_PRODUCTION, "docker/compose/production/docker-compose.monitoring.yml"]
)
def test_production_grafana_has_no_built_in_password(name):
    grafana = yaml.safe_load((_ROOT / name).read_text())["services"]["grafana"]
    passwords = [line for line in grafana["environment"] if "ADMIN_PASSWORD" in line]
    # Compose stops with the message if the variable is unset or empty.
    assert [line.partition("=")[2][:26] for line in passwords] == ["${GRAFANA_ADMIN_PASSWORD:?"]
