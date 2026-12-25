"""HTTP rules for the operator's own endpoints: no redirect to another host, no proxy.

A redirect or a proxy would hand the source text or key of a request to a server that
nobody configured. Hosted endpoints keep the normal client behavior.
"""

from __future__ import annotations

import re
from importlib import import_module
from typing import Any, Optional
from urllib import request
from urllib.parse import urlsplit

from .settings import ModelEndpointRefused, endpoint_is_self_hosted, shown_host

_REFUSAL = "refused_redirect"


def _redirect_refusal(setting: str, own: str, target: Optional[str]) -> ModelEndpointRefused:
    """Explain a refusal. A missing *target* means an address that is absent or unreadable.

    *own* is the :func:`shown_host` of the configured address.
    """
    # Bounded, and never with credentials: the message is safe to log.
    own, other = (re.sub(r"[^\w.: -]", "?", h or "", flags=re.ASCII)[:80] for h in (own, target))
    return ModelEndpointRefused(
        f"Set {setting} to the final address of your own server. {own} redirected a request to "
        f"{other or 'a missing or unreadable address'}, and only the configured host may "
        "receive it."
    )


def openai_client_options(url: str, setting: str, *, asynchronous: bool = False) -> dict[str, Any]:
    """Return the extra OpenAI client options for *url*. *setting* is its variable.

    A refused redirect ends the request with the SDK's own status error, which it does not
    retry. :func:`refused_redirect` turns that error into the refusal.
    """
    if not endpoint_is_self_hosted(url):
        return {}
    from openai import DEFAULT_CONNECTION_LIMITS as limits
    from openai import DefaultAsyncHttpxClient, DefaultHttpxClient

    # openai 3 uses httpx2 instead of httpx. Their objects do not mix.
    httpx: Any = import_module(type(limits).__module__.partition(".")[0])
    own = httpx.URL(url).raw_host

    def refusal_of(request: Any, response: Any) -> Any:
        """Return the final answer to a refused redirect, or None if *response* may be used."""
        if response.status_code not in (301, 302, 303, 307, 308):
            return None
        location, target = response.headers.pop("location", ""), None
        try:
            # Clients disagree on where the host ends if there is a backslash.
            if location and "\\" not in location:
                target = request.url.join(httpx.URL(location))
        except httpx.InvalidURL, ValueError:
            pass
        if target and (target.scheme not in ("http", "https") or (target.port or 0) > 65535):
            target = None
        if target and target.raw_host == own:
            response.headers["location"] = str(target)
            return None
        if target and b"%" in target.raw_host:
            target = None  # The client escaped what it could not read as a host name.
        refusal = _redirect_refusal(
            setting,
            shown_host(url),
            target.raw_host.decode("ascii") if target else None,
        )
        # Raising here, or a body that breaks while it is read, would look like a lost
        # connection: the SDK would retry, and report only the last failure. So the answer
        # is final, and the server's own body is never read.
        return httpx.Response(
            response.status_code,
            headers={"x-should-retry": "false"},
            content=b"",
            extensions={_REFUSAL: refusal},
        )

    # An explicit transport ignores the proxy variables but still honors SSL_CERT_FILE,
    # which ``trust_env=False`` would not. It sees every response before the client does.
    if asynchronous:

        class AsyncTransport(httpx.AsyncHTTPTransport):
            async def handle_async_request(self, request: Any) -> Any:
                response = await super().handle_async_request(request)
                if (final := refusal_of(request, response)) is None:
                    return response
                try:
                    await response.aclose()
                except Exception:
                    pass  # The connection is lost, and the refusal still stands.
                return final

        return {"http_client": DefaultAsyncHttpxClient(transport=AsyncTransport(limits=limits))}

    class Transport(httpx.HTTPTransport):
        def handle_request(self, request: Any) -> Any:
            response = super().handle_request(request)
            if (final := refusal_of(request, response)) is None:
                return response
            try:
                response.close()
            except Exception:
                pass  # The connection is lost, and the refusal still stands.
            return final

    class Client(DefaultHttpxClient):
        def __del__(self) -> None:
            # The SDK's own client closes itself too when its owner is dropped.
            try:
                self.close()
            except Exception:
                pass

    return {"http_client": Client(transport=Transport(limits=limits))}


def refused_redirect(exc: BaseException) -> Optional[ModelEndpointRefused]:
    """Return the refused redirect behind an OpenAI client's error, if there is one."""
    refusal = getattr(getattr(exc, "response", None), "extensions", {}).get(_REFUSAL)
    return refusal if isinstance(refusal, ModelEndpointRefused) else None


class _SameHostRedirects(request.HTTPRedirectHandler):
    def __init__(self, setting: str, own: str) -> None:
        self._setting = setting
        self._own = own  # For messages only.

    def http_error_302(
        self, req: request.Request, fp: Any, code: int, msg: str, headers: Any
    ) -> Any:
        location = headers.get("location") or headers.get("uri")
        try:
            readable = (
                location
                and "\\" not in location
                and urlsplit(location).scheme in ("", "http", "https")
            )
        except ValueError:
            readable = False
        if not readable:
            fp.close()
            raise _redirect_refusal(self._setting, self._own, None)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(
        self, req: request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> Optional[request.Request]:
        own, target = urlsplit(req.full_url).hostname, None
        try:
            parts = urlsplit(newurl)
            _ = parts.port  # Raises for a bad one.
            # urllib would take credentials for a part of the host name.
            if "@" not in parts.netloc or parts.hostname != own:
                target = parts.hostname
        except ValueError:
            pass
        if target != own:
            fp.close()
            raise _redirect_refusal(self._setting, self._own, target)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_request(req: request.Request, setting: str, *, timeout: float, proxy: bool = False) -> Any:
    """Open *req* like ``urlopen``, under the rules for an own endpoint.

    ``proxy`` keeps the proxy variables, for a service whose real client uses them.
    """
    if not endpoint_is_self_hosted(req.full_url):
        return request.urlopen(req, timeout=timeout)
    handlers: list[request.BaseHandler] = [_SameHostRedirects(setting, shown_host(req.full_url))]
    if not proxy:
        handlers.append(request.ProxyHandler({}))
    return request.build_opener(*handlers).open(req, timeout=timeout)
