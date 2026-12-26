"""Tests for TokenValidator."""

from __future__ import annotations

import http.client
import logging
import threading
import time
import traceback
import urllib.error
from email.message import Message
from unittest.mock import MagicMock, patch

import pytest

from mcp_server.security import token_validator
from mcp_server.security.token_validator import InsufficientScopesError, TokenValidator


def _fake_urlopen(scopes: str):
    """Return a context-manager mock whose headers.get returns the given scopes string."""
    resp = MagicMock()
    resp.headers.get = lambda key, default="": scopes if "Scopes" in key else default
    resp.__enter__ = lambda s: resp
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def test_missing_scope_raises():
    with patch(
        "urllib.request.urlopen", return_value=_fake_urlopen("contents:read, metadata:read")
    ):
        with pytest.raises(InsufficientScopesError) as exc_info:
            TokenValidator.validate_scopes(["attestations:write"], token="fake-token")
    assert "attestations:write" in str(exc_info.value)


def test_sufficient_scopes_returns_none():
    with patch(
        "urllib.request.urlopen", return_value=_fake_urlopen("contents:read, metadata:read")
    ):
        result = TokenValidator.validate_scopes(["contents:read"], token="fake-token")
    assert result is None


def test_no_token_no_require_flag_no_raise(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("MCP_REQUIRE_TOKEN_SCOPES", raising=False)
    with patch("urllib.request.urlopen") as mock_open:
        TokenValidator.validate_scopes(["contents:read"])
        mock_open.assert_not_called()


def test_no_token_require_flag_raises(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("MCP_REQUIRE_TOKEN_SCOPES", "1")
    with pytest.raises(InsufficientScopesError, match="GITHUB_TOKEN unset"):
        TokenValidator.validate_scopes(["contents:read"])


def test_multiple_scopes_all_granted():
    scopes_str = "contents:read, metadata:read, actions:read, actions:write, attestations:write"
    with patch("urllib.request.urlopen", return_value=_fake_urlopen(scopes_str)):
        result = TokenValidator.validate_scopes(
            [
                "contents:read",
                "metadata:read",
                "actions:read",
                "actions:write",
                "attestations:write",
            ],
            token="fake-token",
        )
    assert result is None


def test_multiple_scopes_partial_missing():
    scopes_str = "contents:read, metadata:read"
    with patch("urllib.request.urlopen", return_value=_fake_urlopen(scopes_str)):
        with pytest.raises(InsufficientScopesError) as exc_info:
            TokenValidator.validate_scopes(
                ["contents:read", "actions:write"],
                token="fake-token",
            )
    assert "actions:write" in str(exc_info.value)


GATEWAY_NEEDS = [
    "contents:read",
    "metadata:read",
    "actions:read",
    "actions:write",
    "attestations:write",
]


def _answer(**headers: str):
    """A GitHub answer with real header semantics: an unsent header is absent."""
    resp = MagicMock()
    resp.headers = Message()
    for name, value in headers.items():
        resp.headers[name.replace("_", "-")] = value
    resp.__enter__ = lambda s: resp
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def _status(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.github.com/user", code, "no", Message(), None)


UNREADABLE = [
    pytest.param({"return_value": _answer()}, id="fine-grained-token"),
    pytest.param({"return_value": _answer(X_OAuth_Scopes="")}, id="empty-header"),
    pytest.param({"side_effect": _status(403)}, id="app-token"),
    pytest.param({"side_effect": _status(502)}, id="github-is-down"),
    pytest.param({"side_effect": urllib.error.URLError("no route")}, id="no-network"),
    pytest.param({"side_effect": TimeoutError()}, id="timeout"),
    pytest.param({"side_effect": http.client.BadStatusLine("x")}, id="broken-answer"),
]


@pytest.mark.parametrize("scopes", ["repo", "gist, read:org, repo, workflow"])
def test_the_classic_repo_scope_covers_what_the_gateway_needs(monkeypatch, scopes):
    monkeypatch.setenv("MCP_REQUIRE_TOKEN_SCOPES", "1")
    with patch("urllib.request.urlopen", return_value=_answer(X_OAuth_Scopes=scopes)):
        TokenValidator.validate_scopes(GATEWAY_NEEDS, token="fake-token")


@pytest.mark.parametrize("scopes", ["workflow", "read:org", "public_repo", "repo:status"])
def test_other_classic_scopes_do_not_count_as_repo(monkeypatch, scopes):
    monkeypatch.delenv("MCP_REQUIRE_TOKEN_SCOPES", raising=False)
    with patch("urllib.request.urlopen", return_value=_answer(X_OAuth_Scopes=scopes)):
        with pytest.raises(InsufficientScopesError, match="actions:write") as error:
            TokenValidator.validate_scopes(GATEWAY_NEEDS, token="fake-token")
    # The missing names cannot be chosen for a classic token.
    assert "A classic token needs the scope 'repo'" in str(error.value)


@pytest.mark.parametrize("answer", UNREADABLE)
def test_unreadable_permissions_warn_and_continue(monkeypatch, caplog, answer):
    monkeypatch.delenv("MCP_REQUIRE_TOKEN_SCOPES", raising=False)
    with patch("urllib.request.urlopen", **answer), caplog.at_level(logging.WARNING):
        TokenValidator.validate_scopes(GATEWAY_NEEDS, token="fake-token")
    assert "could not be checked" in caplog.text
    assert "fake-token" not in caplog.text


@pytest.mark.parametrize("answer", UNREADABLE)
def test_unreadable_permissions_stop_the_start_when_required(monkeypatch, answer):
    monkeypatch.setenv("MCP_REQUIRE_TOKEN_SCOPES", "1")
    with patch("urllib.request.urlopen", **answer):
        with pytest.raises(InsufficientScopesError, match="MCP_REQUIRE_TOKEN_SCOPES=1"):
            TokenValidator.validate_scopes(GATEWAY_NEEDS, token="fake-token")


def test_a_rejected_token_is_an_error(monkeypatch):
    monkeypatch.delenv("MCP_REQUIRE_TOKEN_SCOPES", raising=False)
    with patch("urllib.request.urlopen", side_effect=_status(401)):
        with pytest.raises(InsufficientScopesError, match="rejected GITHUB_TOKEN"):
            TokenValidator.validate_scopes(GATEWAY_NEEDS, token="fake-token")


def test_a_blank_token_counts_as_unset(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", " ")
    monkeypatch.delenv("MCP_REQUIRE_TOKEN_SCOPES", raising=False)
    with patch("urllib.request.urlopen") as mock_open:
        TokenValidator.validate_scopes(GATEWAY_NEEDS)
        mock_open.assert_not_called()


@pytest.mark.parametrize("ending", ["\n", "\r\n", " "])
def test_a_line_break_after_the_token_is_ignored(monkeypatch, ending):
    monkeypatch.setenv("GITHUB_TOKEN", f"fake-token{ending}")
    with patch("urllib.request.urlopen", return_value=_answer(X_OAuth_Scopes="repo")) as ask:
        TokenValidator.validate_scopes(GATEWAY_NEEDS)
    assert ask.call_args.args[0].get_header("Authorization") == "Bearer fake-token"


@pytest.mark.parametrize("token", ["fake\ntoken", "fake\u2026token"])
def test_an_unusable_token_is_refused_without_repeating_it(monkeypatch, capfd, token):
    # The header is refused before anything is sent.
    monkeypatch.setattr("socket.create_connection", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("ssl.SSLContext.wrap_socket", MagicMock(return_value=MagicMock()))
    with pytest.raises(InsufficientScopesError, match="character") as error:
        TokenValidator.validate_scopes(GATEWAY_NEEDS, token=token)

    shown = "".join(traceback.format_exception(error.value)) + "".join(capfd.readouterr())
    for secret in (token, repr(token)[1:-1], "fake"):
        assert secret not in shown
    assert error.value.__context__ is None


def test_the_question_to_github_has_one_time_limit(monkeypatch, caplog):
    """A slow answer resets the timeout of a connection with every line."""
    monkeypatch.delenv("MCP_REQUIRE_TOKEN_SCOPES", raising=False)
    assert token_validator.ANSWER_SECONDS == 10
    monkeypatch.setattr(token_validator, "ANSWER_SECONDS", 0.1)
    release = threading.Event()
    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: release.wait(30)):
        start = time.monotonic()
        try:
            TokenValidator.validate_scopes(GATEWAY_NEEDS, token="fake-token")
        finally:
            release.set()
    assert time.monotonic() - start < 10
    assert "did not answer within" in caplog.text


@pytest.mark.parametrize("proxy", ["http:/proxy:3128", "http://.proxy.corp:3128"])
def test_a_malformed_proxy_setting_is_not_blamed_on_the_token(monkeypatch, caplog, proxy):
    monkeypatch.setenv("https_proxy", proxy)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("MCP_REQUIRE_TOKEN_SCOPES", raising=False)
    with caplog.at_level(logging.WARNING):
        TokenValidator.validate_scopes(["contents:read"], token="ghp_plain")
    assert "could not be checked" in caplog.text
    assert "ghp_plain" not in caplog.text and "character" not in caplog.text


@pytest.mark.parametrize("bad", [" ", "\n\t", "\0", "\x7f", "\u00e9", "\u2026"])
def test_a_character_no_token_has_stops_the_start_without_asking(monkeypatch, bad):
    monkeypatch.delenv("MCP_REQUIRE_TOKEN_SCOPES", raising=False)
    with patch("urllib.request.urlopen") as ask:
        with pytest.raises(InsufficientScopesError, match="character") as error:
            TokenValidator.validate_scopes(["contents:read"], token=f"ghp_a{bad}b")
    ask.assert_not_called()
    assert "ghp_a" not in str(error.value)
