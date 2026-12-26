"""Which accounts and which answers the HTTP routes admit."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from mcp_server import __version__, gateway
from mcp_server.cache import QueryResultCache
from mcp_server.graph.interfaces import EdgeType, GraphCutResult, GraphEdge, GraphNode
from mcp_server.security import AuthManager, SecurityConfig, UserRole


@pytest.fixture
def auth(monkeypatch) -> AuthManager:
    config = SecurityConfig(jwt_secret_key="k" * 32, rate_limit_requests=10_000)
    manager = AuthManager(config)
    monkeypatch.setattr(gateway, "auth_manager", manager)
    monkeypatch.setattr(gateway, "security_config", config)
    monkeypatch.setattr(gateway.app.state, "auth_manager", manager, raising=False)
    return manager


@pytest.fixture
def client(auth):
    client = TestClient(gateway.app, raise_server_exceptions=False)
    yield client
    client.close()


def _user(auth: AuthManager, role: UserRole = UserRole.ADMIN):
    name = f"account_{role.value}"
    return asyncio.run(
        auth.create_user(name, "Account-Pass-123!", email=f"{name}@test.local", role=role)
    )


def _headers(auth: AuthManager, role: UserRole = UserRole.ADMIN) -> dict[str, str]:
    token = asyncio.run(auth.create_access_token(_user(auth, role)))
    return {"Authorization": f"Bearer {token}"}


# MCP_ALLOWED_ROOTS


@pytest.fixture
def repo(monkeypatch, tmp_path):
    """A repository of which only ``open`` may be shown when the roots are set."""
    root = tmp_path / "repo"
    for name in ("open", "closed"):
        (root / name).mkdir(parents=True)
        (root / name / "code.py").write_text("def thing(): ...\n", encoding="utf-8")
    ctx = SimpleNamespace(
        repo_id="registered",
        generation_key="g",
        workspace_root=root,
        sqlite_store=SimpleNamespace(
            get_all_files=lambda: [{"path": str(root / n / "code.py")} for n in ("open", "closed")]
        ),
    )
    dispatcher = Mock()
    monkeypatch.setattr(gateway, "get_repo_ctx", lambda request: ctx)
    monkeypatch.setattr(gateway, "_require_current_generation", lambda ctx: None)
    monkeypatch.setattr(gateway, "repo_resolver", None)
    monkeypatch.setattr(gateway, "query_cache", None)
    monkeypatch.setattr(gateway, "dispatcher", dispatcher)
    monkeypatch.delenv("MCP_ALLOWED_ROOTS", raising=False)
    return SimpleNamespace(
        root=root,
        dispatcher=dispatcher,
        open=str(root / "open" / "code.py"),
        closed=str(root / "closed" / "code.py"),
        restrict=lambda: monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(root / "open")),
    )


def _definition(path: str) -> dict:
    return {
        "symbol": "thing",
        "kind": "function",
        "language": "python",
        "signature": "def thing()",
        "doc": None,
        "defined_in": path,
        "start_line": 1,
        "end_line": 1,
        "span": (0, 5),
    }


@pytest.mark.parametrize("relative", [False, True])
def test_symbol_is_shown_only_inside_the_allowed_roots(client, auth, repo, relative):
    headers = _headers(auth)
    closed = "closed/code.py" if relative else repo.closed
    repo.dispatcher.lookup.return_value = _definition(closed)

    assert client.get("/symbol?symbol=thing", headers=headers).json()["defined_in"] == closed

    repo.restrict()
    answer = client.get("/symbol?symbol=thing", headers=headers)
    assert (answer.status_code, answer.json()) == (200, None)

    allowed = "open/code.py" if relative else repo.open
    repo.dispatcher.lookup.return_value = _definition(allowed)
    assert client.get("/symbol?symbol=thing", headers=headers).json()["defined_in"] == allowed


def test_cached_symbol_is_checked_against_the_current_roots(client, auth, repo, monkeypatch):
    cache = Mock(spec=QueryResultCache)
    cache.config = SimpleNamespace(enabled=True)
    cache.get_cached_result = AsyncMock(return_value=_definition(repo.closed))
    monkeypatch.setattr(gateway, "query_cache", cache)
    headers = _headers(auth)

    assert client.get("/symbol?symbol=thing", headers=headers).json() is not None
    repo.restrict()
    assert client.get("/symbol?symbol=thing", headers=headers).json() is None


@pytest.mark.parametrize("roots", [None, "", "  "])
def test_routes_answer_unchanged_without_allowed_roots(client, auth, repo, monkeypatch, roots):
    if roots is not None:
        monkeypatch.setenv("MCP_ALLOWED_ROOTS", roots)
    row = {"symbol": "thing", "file": "/elsewhere/code.py", "line": 1}
    repo.dispatcher.lookup.return_value = _definition("/elsewhere/code.py")
    repo.dispatcher.get_code_hotspots.return_value = [row]
    headers = _headers(auth)

    assert client.get("/symbol?symbol=thing", headers=headers).json() is not None
    assert client.get("/graph/hotspots", headers=headers).json()["hotspots"] == [row]


@pytest.mark.parametrize(
    "path, method, key",
    [
        ("/graph/dependencies/thing", "find_symbol_dependencies", "dependencies"),
        ("/graph/dependents/thing", "find_symbol_dependents", "dependents"),
        ("/graph/hotspots", "get_code_hotspots", "hotspots"),
    ],
)
def test_graph_lists_show_only_the_allowed_roots(client, auth, repo, path, method, key):
    rows = [{"symbol": "a", "file": repo.open}, {"symbol": "b", "file": repo.closed}]
    getattr(repo.dispatcher, method).return_value = rows
    headers = _headers(auth)

    assert client.get(path, headers=headers).json()[key] == rows
    repo.restrict()
    answer = client.get(path, headers=headers).json()
    assert answer[key] == rows[:1]
    assert answer["count"] == 1


def test_graph_search_shows_only_the_allowed_roots(client, auth, repo):
    repo.dispatcher.graph_search.side_effect = lambda *a, **k: iter(
        [
            {"file": repo.closed, "snippet": "hidden context", "context": True},
            {"file": repo.open, "snippet": "shown context", "context": True},
            {"file": repo.closed, "snippet": "hidden hit"},
            {"file": repo.open, "snippet": "shown hit"},
        ]
    )
    headers = _headers(auth)

    assert client.get("/graph/search?q=x", headers=headers).json()["statistics"] == {
        "total_results": 4,
        "search_results": 2,
        "context_results": 2,
        "expansion_radius": 1,
        "max_context_nodes": 50,
    }
    repo.restrict()
    answer = client.get("/graph/search?q=x", headers=headers)
    assert "hidden" not in answer.text and repo.closed not in answer.text
    assert answer.json()["statistics"]["total_results"] == 2


def test_graph_context_shows_only_the_allowed_roots(client, auth, repo):
    def node(name: str, path: str) -> GraphNode:
        return GraphNode(id=f"{path}:{name}", file_path=path, language="python", symbol=name)

    shown, also_shown, hidden = (
        node("a", repo.open),
        node("b", repo.open),
        node("c", repo.closed),
    )
    repo.dispatcher.get_context_for_symbols.return_value = GraphCutResult(
        selected_nodes=[shown, also_shown, hidden],
        induced_edges=[
            GraphEdge(source_id=shown.id, target_id=also_shown.id, edge_type=EdgeType.CALLS),
            GraphEdge(source_id=shown.id, target_id=hidden.id, edge_type=EdgeType.CALLS),
        ],
        seed_nodes=[shown.id, hidden.id],
        radius=2,
        budget=200,
        total_candidates=3,
        execution_time_ms=0.0,
    )
    headers = _headers(auth)

    def ask():
        return client.post("/graph/context", json={"symbols": ["a"]}, headers=headers)

    assert ask().json()["statistics"]["selected_nodes"] == 3
    repo.restrict()
    answer = ask()
    assert repo.closed not in answer.text
    statistics = answer.json()["statistics"]
    assert [statistics[k] for k in ("selected_nodes", "induced_edges", "seed_nodes")] == [2, 1, 1]


def test_graph_is_built_only_from_files_in_the_allowed_roots(client, auth, repo):
    build = repo.dispatcher._ensure_graph_initialized
    repo.dispatcher.health_check.return_value = {"graph_initialized": True}
    headers = _headers(auth)

    def built(**kwargs):
        build.reset_mock()
        answer = client.post("/graph/initialize", headers=headers, **kwargs)
        return answer, build.call_args and build.call_args.args[0]

    assert built()[1] == [repo.open, repo.closed]
    assert built(json=[repo.closed])[1] == [repo.closed]

    repo.restrict()
    assert built()[1] == [repo.open]
    assert built(json=[repo.open])[1] == [repo.open]
    answer, files = built(json=[repo.open, repo.closed])
    assert answer.status_code == 403
    assert answer.json()["detail"]["code"] == "path_outside_allowed_roots"
    assert files is None


# Refresh tokens


def _login(auth: AuthManager):
    user = _user(auth, UserRole.USER)
    access = asyncio.run(auth.create_access_token(user))
    return asyncio.run(auth.create_refresh_token(user)), {"Authorization": f"Bearer {access}"}


def test_refresh_takes_the_token_from_the_body(client, auth):
    token, _ = _login(auth)

    answer = client.post("/api/v1/auth/refresh", json={"refresh_token": token})

    assert answer.status_code == 200
    assert answer.json()["access_token"]
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": "x"}).status_code == 401


def test_logout_revokes_the_token_from_the_body(client, auth):
    token, headers = _login(auth)

    answer = client.post("/api/v1/auth/logout", json={"refresh_token": token}, headers=headers)

    assert answer.status_code == 200
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": token}).status_code == 401


@pytest.mark.parametrize("body", [{}, {"json": {}}, {"json": {"refresh_token": None}}])
def test_logout_needs_no_refresh_token(client, auth, body):
    _, headers = _login(auth)
    assert client.post("/api/v1/auth/logout", headers=headers, **body).status_code == 200


@pytest.mark.parametrize("name", ["refresh_token", "refresh%5Ftoken"])
@pytest.mark.parametrize("in_body", [False, True])
@pytest.mark.parametrize("route", ["refresh", "logout"])
def test_a_refresh_token_in_the_url_is_refused(client, auth, route, name, in_body):
    token, headers = _login(auth)
    body = {"json": {"refresh_token": token}} if in_body else {}

    answer = client.post(f"/api/v1/auth/{route}?{name}={token}", headers=headers, **body)

    assert answer.status_code == 400
    assert answer.json()["detail"]["code"] == "refresh_token_in_url"
    assert "JSON" in answer.json()["detail"]["message"]
    assert token not in answer.text
    # It was refused before it was used.
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": token}).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        lambda t: {"json": {"token": t}},
        lambda t: {"json": {"refresh_token": [t]}},
        lambda t: {"json": t},
        lambda t: {"content": t},
        lambda t: {"content": t, "headers": {"Content-Type": "text/plain"}},
        lambda t: {"data": {"refresh_token": t}},
    ],
)
@pytest.mark.parametrize("route", ["refresh", "logout"])
def test_an_unreadable_body_is_refused_without_repeating_it(client, auth, route, body):
    token, headers = _login(auth)
    request = body(token)
    request["headers"] = {**headers, **request.get("headers", {})}

    answer = client.post(f"/api/v1/auth/{route}", **request)

    assert answer.status_code == 422
    assert token not in answer.text


@pytest.mark.parametrize("route", ["refresh", "logout"])
@pytest.mark.parametrize("slashes", ["/", "//", "///"])
def test_a_trailing_slash_does_not_repeat_the_token(client, auth, route, slashes):
    token, headers = _login(auth)

    answer = client.post(
        f"/api/v1/auth/{route}{slashes}?refresh_token={token}",
        headers=headers,
        follow_redirects=False,
    )

    assert answer.status_code == 400
    assert token not in answer.text and token not in str(answer.headers)
    body = {"json": {"refresh_token": token}, "headers": headers}
    assert client.post(f"/api/v1/auth/{route}{slashes}", **body).status_code == 200
    assert client.post(f"/api/v1/auth/{route}{slashes}more", **body).status_code == 404


def test_refresh_without_a_body_is_refused(client, auth):
    assert client.post("/api/v1/auth/refresh").status_code == 422


def test_the_api_description_shows_the_refresh_token_in_the_body():
    paths = gateway.app.openapi()["paths"]
    for route, required in (("refresh", True), ("logout", False)):
        operation = paths[f"/api/v1/auth/{route}"]["post"]
        assert not operation.get("parameters")
        assert operation["requestBody"]["required"] is required
        schema = operation["requestBody"]["content"]["application/json"]["schema"]
        assert "refresh_token" in schema["properties"]


# Health details, version, own account


@pytest.mark.parametrize("path", ["/health/detailed", "/health/memory"])
def test_health_details_are_for_administrators(client, auth, path, monkeypatch):
    result = SimpleNamespace(
        component="memory",
        status=SimpleNamespace(value="healthy"),
        message="ok",
        details={},
        timestamp=1.0,
    )
    monkeypatch.setattr(
        gateway,
        "health_checker",
        SimpleNamespace(
            get_overall_health=AsyncMock(return_value=result),
            check_all_components=AsyncMock(return_value=[result]),
            check_component=AsyncMock(return_value=result),
        ),
    )

    assert client.get(path).status_code == 401
    for role in (UserRole.GUEST, UserRole.READONLY, UserRole.USER):
        assert client.get(path, headers=_headers(auth, role)).status_code == 403
    answer = client.get(path, headers=_headers(auth))
    assert answer.status_code == 200
    assert answer.json()["status"] == "healthy"
    assert client.get("/health").status_code == 200


def test_metrics_report_the_package_version(client, auth):
    answer = client.get("/metrics", headers=_headers(auth))
    assert answer.status_code == 200
    build = next(line for line in answer.text.splitlines() if line.startswith("mcp_build_info{"))
    assert f'version="{__version__}"' in build


def test_status_reports_the_package_version(client, auth, monkeypatch):
    headers = _headers(auth)
    monkeypatch.setattr(gateway, "dispatcher", None)
    assert client.get("/status", headers=headers).json()["version"] == __version__

    monkeypatch.setattr(gateway, "query_cache", None)
    monkeypatch.setattr(gateway, "get_repo_ctx", Mock(return_value=None))
    broken = Mock()
    broken.plugins.side_effect = RuntimeError
    monkeypatch.setattr(gateway, "dispatcher", broken)
    failed = client.get("/status", headers=headers).json()
    assert (failed["status"], failed["version"]) == ("error", __version__)


def test_me_returns_the_stored_account(client, auth):
    user = _user(auth, UserRole.USER)
    login = {"username": user.username, "password": "Account-Pass-123!"}
    token = client.post("/api/v1/auth/login", json=login).json()["access_token"]

    answer = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})

    assert answer.json() == {
        "id": user.id,
        "username": user.username,
        "email": "account_user@test.local",
        "role": "user",
        "permissions": ["read", "write", "execute"],
        "is_active": True,
        "created_at": user.created_at.isoformat(),
        "last_login": user.last_login.isoformat(),
    }
