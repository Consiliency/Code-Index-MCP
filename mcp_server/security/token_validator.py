"""Token scope validator."""

from __future__ import annotations

import http.client
import logging
import os
import queue
import threading
import urllib.error
import urllib.request
from typing import Iterable, Optional

from mcp_server.core.errors import MCPError

logger = logging.getLogger(__name__)

# GitHub reports classic scopes, which are coarser than the permissions asked for here. With
# ``repo``, a classic token may do whatever its owner may do in a repository, and that includes
# creating attestations: only fine-grained tokens need a permission of their own for them.
_CLASSIC_SCOPES = {
    "repo": frozenset(
        {
            "contents:read",
            "metadata:read",
            "actions:read",
            "actions:write",
            "attestations:write",
        }
    ),
}


ANSWER_SECONDS = 10

_UNUSABLE = "GITHUB_TOKEN has a character that no token has. Replace it, or unset it."


class InsufficientScopesError(MCPError):
    pass


def _ask_github(token: str) -> tuple[set[str], str]:
    """The scopes GitHub reports for this token, or none and the reason why."""
    req = urllib.request.Request(
        "https://api.github.com/user",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=ANSWER_SECONDS) as resp:
            header = resp.headers.get("X-OAuth-Scopes", "") or ""
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise InsufficientScopesError(
                "GitHub rejected GITHUB_TOKEN. Replace it, or unset it to start without one."
            ) from None
        # App tokens have no user, so GitHub refuses this question for them.
        return set(), f"GitHub answered with status {exc.code}"
    except (OSError, http.client.HTTPException) as exc:
        return set(), f"GitHub could not be reached ({type(exc).__name__})"
    scopes = {s.strip() for s in header.split(",") if s.strip()}
    return scopes, "GitHub reports no scopes for fine-grained and app tokens"


def _reported_scopes(token: str) -> tuple[set[str], str]:
    """Ask GitHub, but hold up the start for ANSWER_SECONDS at most.

    The timeout of a connection covers each wait on its own, not the whole answer.
    """
    answers: queue.SimpleQueue[tuple[set[str], str] | InsufficientScopesError] = queue.SimpleQueue()

    def ask() -> None:
        try:
            answers.put(_ask_github(token))
        except InsufficientScopesError as exc:
            answers.put(exc)
        except Exception as exc:
            # Name the kind only: the message of an error can quote the header or a proxy address.
            answers.put((set(), f"the question to GitHub failed ({type(exc).__name__})"))

    threading.Thread(target=ask, name="github-token-check", daemon=True).start()
    try:
        answer = answers.get(timeout=ANSWER_SECONDS)
    except queue.Empty:
        return set(), f"GitHub did not answer within {ANSWER_SECONDS} seconds"
    if isinstance(answer, InsufficientScopesError):
        raise answer from None
    return answer


class TokenValidator:
    @classmethod
    def validate_scopes(
        cls,
        required: Iterable[str],
        *,
        token: Optional[str] = None,
    ) -> None:
        """Raise if the token is known to lack a required permission.

        Permissions that cannot be read only cause a warning, unless
        MCP_REQUIRE_TOKEN_SCOPES=1 asks for proof.
        """
        # A secret read from a file often ends with a line break.
        token = (token if token is not None else os.environ.get("GITHUB_TOKEN") or "").strip()
        require_flag = os.environ.get("MCP_REQUIRE_TOKEN_SCOPES") == "1"
        if not token:
            if require_flag:
                raise InsufficientScopesError("GITHUB_TOKEN unset but MCP_REQUIRE_TOKEN_SCOPES=1")
            logger.warning("GITHUB_TOKEN unset; skipping scope validation")
            return
        if not token.isascii() or not token.isprintable() or " " in token:
            raise InsufficientScopesError(_UNUSABLE)
        reported, reason = _reported_scopes(token)
        if not reported:
            message = f"The permissions of GITHUB_TOKEN could not be checked: {reason}"
            if require_flag:
                raise InsufficientScopesError(f"{message}, but MCP_REQUIRE_TOKEN_SCOPES=1")
            logger.warning("%s. Continuing.", message)
            return
        granted = reported.union(*(_CLASSIC_SCOPES.get(scope, ()) for scope in reported))
        missing = set(required) - granted
        if missing:
            raise InsufficientScopesError(
                f"GITHUB_TOKEN missing required scopes: {sorted(missing)}; "
                f"granted={sorted(reported)}. A classic token needs the scope 'repo'."
            )
