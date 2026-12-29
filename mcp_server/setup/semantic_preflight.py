"""Semantic stack readiness checks for CLI and gateway startup."""

from __future__ import annotations

import http.client
import json
import os
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
from urllib import error, request
from urllib.parse import urlsplit

from mcp_server.artifacts.semantic_namespace import SemanticNamespaceResolver
from mcp_server.artifacts.semantic_profiles import SemanticProfile, SemanticProfileRegistry
from mcp_server.config.env_vars import QdrantAuthConfigError, resolve_qdrant_server_api_key
from mcp_server.config.model_http import open_request
from mcp_server.config.settings import (
    HIDDEN_ADDRESS,
    ModelEndpointRefused,
    Settings,
    commercial_egress_allowed,
    embedding_endpoint,
    endpoint_api_key,
    endpoint_egress_allowed,
    fallback_embedding_address,
    is_key_variable,
    learned_models_allowed,
    permitted_api_key,
    profile_endpoint_setting,
    require_sendable_key,
    shown_address,
    summaries_off_reason,
    voyage_api_key,
)


class ServiceStatus(str, Enum):
    """Result status for a preflight check."""

    READY = "ready"
    UNREACHABLE = "unreachable"
    MISCONFIGURED = "misconfigured"
    DISABLED = "disabled"


@dataclass(frozen=True)
class CheckResult:
    """Single check result returned by preflight."""

    name: str
    status: ServiceStatus
    message: str
    details: Dict[str, Any] = field(default_factory=dict)
    fixes: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when the check passed."""
        return self.status == ServiceStatus.READY


@dataclass(frozen=True)
class EnrichmentModelResolution:
    """Resolved enrichment-model choice for a profile endpoint."""

    configured_model: str
    effective_model: str
    resolution_strategy: str
    available_models: List[str] = field(default_factory=list)
    models_probe_verified: bool = False
    probe_failure: Optional[str] = None
    #: The operator's own server redirected the probe, and the redirect was refused.
    probe_redirected: bool = False
    #: No connection to the server could be made, so another request would fail too.
    probe_unconnected: bool = False

    @property
    def compatibility_considered(self) -> bool:
        """Whether the endpoint model list was consulted."""
        return self.models_probe_verified and bool(self.available_models)


@dataclass(frozen=True)
class SemanticWriteBlocker:
    """Structured fail-closed blocker for semantic vector writes."""

    code: str
    message: str
    failing_checks: List[Dict[str, Any]]
    remediation: List[str] = field(default_factory=list)
    can_write_semantic_vectors: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "failing_checks": list(self.failing_checks),
            "remediation": list(self.remediation),
            "can_write_semantic_vectors": self.can_write_semantic_vectors,
        }


@dataclass(frozen=True)
class SemanticPreflightReport:
    """Full readiness report for semantic stack usage."""

    overall_ready: bool
    strict_mode: bool
    qdrant: CheckResult
    embedding: CheckResult
    profiles: CheckResult
    enrichment: CheckResult
    collection: CheckResult
    can_write_semantic_vectors: bool
    blocker: Optional[SemanticWriteBlocker] = None
    warnings: List[str] = field(default_factory=list)
    effective_config: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize report for status APIs and JSON CLI output."""

        def _check_to_dict(check: CheckResult) -> Dict[str, Any]:
            return {
                "name": check.name,
                "status": check.status.value,
                "message": check.message,
                "details": check.details,
                "fixes": check.fixes,
            }

        return {
            "overall_ready": self.overall_ready,
            "strict_mode": self.strict_mode,
            "qdrant": _check_to_dict(self.qdrant),
            "embedding": _check_to_dict(self.embedding),
            "profiles": _check_to_dict(self.profiles),
            "enrichment": _check_to_dict(self.enrichment),
            "collection": _check_to_dict(self.collection),
            "can_write_semantic_vectors": self.can_write_semantic_vectors,
            "blocker": None if self.blocker is None else self.blocker.to_dict(),
            "warnings": list(self.warnings),
            "effective_config": dict(self.effective_config),
        }


@dataclass(frozen=True)
class CollectionBootstrapResult:
    """Outcome of active-profile collection bootstrap evaluation."""

    status: str
    message: str
    profile_id: Optional[str]
    collection_name: Optional[str]
    normalized_collection_name: Optional[str]
    qdrant_url: Optional[str]
    expected_dimension: Optional[int]
    expected_distance_metric: Optional[str]
    blocker: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "message": self.message,
            "profile_id": self.profile_id,
            "collection_name": self.collection_name,
            "normalized_collection_name": self.normalized_collection_name,
            "qdrant_url": self.qdrant_url,
            "expected_dimension": self.expected_dimension,
            "expected_distance_metric": self.expected_distance_metric,
            "blocker": self.blocker,
        }


_MAX_ANSWER_BYTES = 16 * 1024 * 1024


class _UnusableAnswer(ValueError):
    """The server's answer has the wrong shape. The text is ours and quotes none of it."""


def _read_answer(response: Any, timeout_s: float) -> bytes:
    """Read a whole answer within *timeout_s*.

    The limit of the connection applies to each wait. A server that keeps sending a little
    would otherwise hold the caller, such as the start of the gateway, without end.
    """
    deadline = time.monotonic() + timeout_s
    body = bytearray()
    while chunk := response.read1(65536):
        body += chunk
        if len(body) > _MAX_ANSWER_BYTES:
            raise _UnusableAnswer("The answer is too long")
        if time.monotonic() > deadline:
            raise TimeoutError("The answer did not end within the time limit")
    if getattr(response, "length", None):
        raise http.client.IncompleteRead(bytes(body))
    return bytes(body)


def _http_request_json(
    url: str,
    *,
    setting: str,
    timeout_s: float,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Send one probe. *setting* is the variable that holds the endpoint's address."""
    body = None
    merged_headers = dict(headers or {})
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        merged_headers.setdefault("Content-Type", "application/json")
    req = request.Request(url, data=body, headers=merged_headers, method=method)
    # The Qdrant client itself uses the proxy variables, so its probe must do the same.
    with open_request(req, setting, timeout=timeout_s, proxy=setting == "QDRANT_URL") as response:
        content = _read_answer(response, timeout_s).decode("utf-8")
    answer = json.loads(content) if content else {}
    if not isinstance(answer, dict):
        raise _UnusableAnswer("The answer is not a JSON object")
    return answer


def _http_get_json(
    url: str, timeout_s: float, headers: Optional[Dict[str, str]] = None, *, setting: str
) -> Dict[str, Any]:
    return _http_request_json(
        url, setting=setting, timeout_s=timeout_s, method="GET", headers=headers
    )


def _http_post_json(
    url: str,
    payload: Dict[str, Any],
    *,
    setting: str,
    timeout_s: float,
    headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    return _http_request_json(
        url,
        setting=setting,
        timeout_s=timeout_s,
        method="POST",
        payload=payload,
        headers=headers,
    )


def _read_http_error(
    exc: error.HTTPError, key: Optional[str] = None, *, timeout_s: float
) -> Tuple[int, str]:
    """Return the status and the body, without *key* if the server repeats it."""
    try:
        body = _read_answer(exc, timeout_s).decode("utf-8", errors="replace")
    except Exception:
        body = str(exc)
    return exc.code, _without_key(body, key)


#: What a probe can raise if the server is away or its answer is unusable.
_PROBE_ERRORS = (OSError, ValueError, http.client.HTTPException, RecursionError)


def _section(answer: Any, *names: str) -> Any:
    """Return a nested value of a JSON answer, or None if the answer has another shape."""
    for name in names:
        answer = answer.get(name) if isinstance(answer, dict) else None
    return answer


def _without_key(text: str, key: Optional[str]) -> str:
    """Return *text* without *key*, in case the server or a client repeats it.

    A key under 8 characters is a dummy such as ``x``. Replacing it would garble the text.
    """
    key = (key or "").strip()
    return text.replace(key, "[redacted]") if len(key) >= 8 else text


def _shown_variable(name: str) -> str:
    """Return the configured name of a key's variable, unless it may be a key itself."""
    return name if is_key_variable(name) else "(not shown: not the name of a key variable)"


def _not_connected(exc: Exception) -> bool:
    """Return whether urllib failed before the server could answer anything."""
    return isinstance(exc, error.URLError) and not isinstance(exc, error.HTTPError)


def _same_server(url: str, other: str) -> bool:
    try:
        servers = [
            (parts.scheme, parts.hostname, parts.port)
            for parts in (urlsplit(address.strip()) for address in (url, other))
        ]
    except ValueError:
        return False
    return servers[0] == servers[1] and bool(servers[0][1])


def _key_present(name: str) -> bool:
    """Return whether the variable holds a key. A blank one counts as missing."""
    return bool((os.getenv(name) or "").strip())


def _unreachable(address: str, exc: Exception) -> str:
    """Say why the server at *address*, as :func:`shown_address` gave it, did not answer.

    Only system errors and decoding errors keep their text. Others, such as an HTTPException,
    can quote the address, a header or whatever the server sent. So can any error if the
    address itself is not fit to be shown.
    """
    known = isinstance(exc, (OSError, _UnusableAnswer, json.JSONDecodeError, UnicodeDecodeError))
    return str(exc) if known and address != HIDDEN_ADDRESS else type(exc).__name__


def _redacted_auth_headers(api_key_env: str) -> Dict[str, str]:
    api_key = os.getenv(api_key_env)
    if not api_key:
        return {}
    return {"Authorization": f"Bearer {api_key}"}


def _qdrant_auth_headers() -> Dict[str, str]:
    """Qdrant API-key header.

    Raises QdrantAuthConfigError when a required key is missing, and ModelEndpointRefused
    for a key that cannot be sent.
    """
    api_key = resolve_qdrant_server_api_key()
    if not api_key:
        return {}
    require_sendable_key("QDRANT_API_KEY", api_key)
    return {"api-key": api_key}


_QDRANT_API_KEY_FIX = "Set QDRANT_API_KEY to the server's API key (QDRANT__SERVICE__API_KEY)"


def _refused_result(name: str, refusal: str, details: Dict[str, Any]) -> CheckResult:
    """Report a setup that the indexer or summary writer would refuse to use."""
    return _build_unavailable_result(
        name=name,
        message=refusal,
        failure_class="model_endpoint_refused",
        details=details,
        fixes=["Change the setting named in the message, then re-run semantic preflight"],
    )


def _build_unavailable_result(
    *,
    name: str,
    message: str,
    failure_class: str,
    details: Optional[Dict[str, Any]] = None,
    fixes: Optional[List[str]] = None,
) -> CheckResult:
    return CheckResult(
        name=name,
        status=ServiceStatus.MISCONFIGURED,
        message=message,
        details={"failure_class": failure_class, **(details or {})},
        fixes=list(fixes or []),
    )


def _detect_model_failure(body: str) -> Optional[str]:
    lowered = body.lower()
    if "model" in lowered and (
        "not found" in lowered
        or "does not exist" in lowered
        or "unsupported" in lowered
        or "unknown" in lowered
    ):
        return "wrong_chat_model"
    return None


def _extract_model_ids(payload: Any) -> List[str]:
    """Return served model IDs. Raise _UnusableAnswer when the payload is not a model list."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise _UnusableAnswer("Model list response is malformed")
    model_ids = []
    for item in data:
        model_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(model_id, str) or not model_id.strip():
            raise _UnusableAnswer("Model list response contains an invalid model ID")
        model_ids.append(model_id.strip())
    return model_ids


def _enrichment_denied(base_url: str) -> Optional[str]:
    """Explain why policy forbids a model request to this endpoint right now, if it does."""
    if not learned_models_allowed():
        return "Deployment profile forbids learned models"
    if base_url and not endpoint_egress_allowed(base_url):
        return "Deployment profile forbids the configured commercial enrichment endpoint"
    return None


def resolve_enrichment_model(
    *,
    base_url: str,
    configured_model: str,
    api_key_env: str,
    timeout_s: float,
) -> EnrichmentModelResolution:
    """Resolve the effective enrichment model for the active endpoint.

    The current compatibility path is intentionally narrow: when the configured
    local default is the `chat` alias and the endpoint advertises exactly one
    served model, use that single served model as the effective target.

    A denied, failed or malformed probe is unverified and keeps the configured
    model, so it can still be tried but never proves which model answered.
    """
    if denial := _enrichment_denied(base_url):
        return EnrichmentModelResolution(
            configured_model=configured_model,
            effective_model=configured_model,
            resolution_strategy="deployment_policy",
            probe_failure=denial,
        )
    probe_url = base_url.rstrip("/") + "/models"
    try:
        payload = _http_request_json(
            probe_url,
            setting=profile_endpoint_setting("SEMANTIC_ENRICHMENT_BASE_URL", "enrichment_api_base"),
            timeout_s=timeout_s,
            headers=_redacted_auth_headers(api_key_env),
        )
        model_ids = _extract_model_ids(payload)
    except error.HTTPError as exc:
        status_code, body = _read_http_error(exc, os.getenv(api_key_env), timeout_s=timeout_s)
        return EnrichmentModelResolution(
            configured_model=configured_model,
            effective_model=configured_model,
            resolution_strategy="models_probe_http_error",
            available_models=[],
            models_probe_verified=False,
            probe_failure=f"http_{status_code}:{body}",
        )
    except (ModelEndpointRefused, *_PROBE_ERRORS) as exc:
        return EnrichmentModelResolution(
            configured_model=configured_model,
            effective_model=configured_model,
            resolution_strategy="models_probe_unavailable",
            available_models=[],
            models_probe_verified=False,
            probe_failure=(
                str(exc)
                if isinstance(exc, ModelEndpointRefused)
                else _unreachable(shown_address(base_url), exc)
            ),
            probe_redirected=isinstance(exc, ModelEndpointRefused),
            probe_unconnected=_not_connected(exc),
        )

    if configured_model in model_ids:
        return EnrichmentModelResolution(
            configured_model=configured_model,
            effective_model=configured_model,
            resolution_strategy="configured_model_served",
            available_models=model_ids,
            models_probe_verified=True,
        )

    if configured_model == "chat" and len(model_ids) == 1:
        return EnrichmentModelResolution(
            configured_model=configured_model,
            effective_model=model_ids[0],
            resolution_strategy="single_served_model_for_chat_alias",
            available_models=model_ids,
            models_probe_verified=True,
        )

    return EnrichmentModelResolution(
        configured_model=configured_model,
        effective_model=configured_model,
        resolution_strategy="no_compatible_model_found",
        available_models=model_ids,
        models_probe_verified=True,
    )


def check_qdrant(qdrant_url: str, timeout_s: float = 5.0) -> CheckResult:
    """Check Qdrant API reachability."""
    probe = qdrant_url.rstrip("/") + "/collections"
    address = shown_address(qdrant_url)
    try:
        headers = _qdrant_auth_headers()
    except QdrantAuthConfigError as exc:
        return CheckResult(
            name="qdrant",
            status=ServiceStatus.MISCONFIGURED,
            message=str(exc),
            details={"url": address, "failure_class": "qdrant_api_key_missing"},
            fixes=[_QDRANT_API_KEY_FIX],
        )
    except ModelEndpointRefused as exc:
        return _refused_result("qdrant", str(exc), {"url": address})
    try:
        payload = _http_get_json(probe, timeout_s=timeout_s, headers=headers, setting="QDRANT_URL")
        collections = _section(payload, "result", "collections")
        return CheckResult(
            name="qdrant",
            status=ServiceStatus.READY,
            message="Qdrant is reachable",
            details={
                "url": address,
                "collections": len(collections) if isinstance(collections, list) else 0,
                "failure_class": None,
            },
        )
    except ModelEndpointRefused as exc:
        return _refused_result("qdrant", str(exc), {"url": address})
    except error.HTTPError as exc:
        status_code, body = _read_http_error(exc, headers.get("api-key"), timeout_s=timeout_s)
        fixes = [
            "Check the Qdrant server health and route",
            "Or set QDRANT_URL to a reachable server endpoint",
        ]
        if status_code in (401, 403):
            fixes.insert(0, _QDRANT_API_KEY_FIX)
        return CheckResult(
            name="qdrant",
            status=ServiceStatus.UNREACHABLE,
            message=f"Qdrant probe failed at {address} with HTTP {status_code}",
            details={
                "url": address,
                "http_status": status_code,
                "error": body,
                "failure_class": "qdrant_unreachable",
            },
            fixes=fixes,
        )
    except _PROBE_ERRORS as exc:
        reason = _unreachable(address, exc)
        return CheckResult(
            name="qdrant",
            status=ServiceStatus.UNREACHABLE,
            message=f"Qdrant is not reachable at {address}: {reason}",
            details={"url": address, "error": reason, "failure_class": "qdrant_unreachable"},
            fixes=[
                "Run setup semantic to auto-start local Qdrant via Docker",
                "Or set QDRANT_URL to a reachable server endpoint",
            ],
        )


def check_openai_compatible(base_url: str, timeout_s: float = 5.0) -> CheckResult:
    """Check OpenAI-compatible embeddings endpoint reachability."""
    probe = base_url.rstrip("/") + "/models"
    address = shown_address(base_url)
    try:
        payload = _http_get_json(
            probe,
            timeout_s=timeout_s,
            setting=profile_endpoint_setting(
                "SEMANTIC_EMBEDDING_BASE_URL", "the embedding address"
            ),
        )
        data = payload.get("data")
        data = data if isinstance(data, list) else []
        model_ids = [item.get("id") for item in data if isinstance(item, dict)]
        return CheckResult(
            name="embedding_openai_compatible",
            status=ServiceStatus.READY,
            message="OpenAI-compatible embedding endpoint is reachable",
            details={"base_url": address, "models": model_ids[:5], "failure_class": None},
        )
    except ModelEndpointRefused as exc:
        return _refused_result("embedding_openai_compatible", str(exc), {"base_url": address})
    except error.HTTPError as exc:
        status_code, body = _read_http_error(exc, timeout_s=timeout_s)
        return CheckResult(
            name="embedding_openai_compatible",
            status=ServiceStatus.UNREACHABLE,
            message=f"OpenAI-compatible endpoint probe failed with HTTP {status_code}",
            details={
                "base_url": address,
                "http_status": status_code,
                "error": body,
                "failure_class": "embedding_endpoint_unreachable",
            },
            fixes=[
                "Verify the embedding endpoint route and auth configuration",
                "Or point OPENAI_API_BASE to a reachable OpenAI-compatible server",
            ],
        )
    except _PROBE_ERRORS as exc:
        reason = _unreachable(address, exc)
        return CheckResult(
            name="embedding_openai_compatible",
            status=ServiceStatus.UNREACHABLE,
            message=f"OpenAI-compatible endpoint is not reachable at {address}: {reason}",
            details={
                "base_url": address,
                "error": reason,
                "failure_class": "embedding_endpoint_unreachable",
            },
            fixes=[
                "Start vLLM or another OpenAI-compatible embeddings server",
                "Or set OPENAI_API_BASE to a reachable endpoint",
            ],
        )


def check_voyage_key_present() -> CheckResult:
    """Check that Voyage is permitted and its credential is usable."""
    if not learned_models_allowed() or not commercial_egress_allowed():
        return _refused_result(
            "embedding_voyage",
            "Set MCP_DEPLOYMENT_PROFILE=commercial and MCP_ALLOW_COMMERCIAL_EGRESS=1, or select "
            "a semantic profile with a self-hosted embedding endpoint. The deployment profile "
            "forbids Voyage embeddings.",
            {"api_key_env": "VOYAGE_API_KEY"},
        )
    try:
        key = voyage_api_key()
    except ModelEndpointRefused as exc:
        return _refused_result("embedding_voyage", str(exc), {"api_key_env": "VOYAGE_API_KEY"})
    if key:
        return CheckResult(
            name="embedding_voyage",
            status=ServiceStatus.READY,
            message="Voyage API key is configured",
            details={
                "api_key_env": "VOYAGE_API_KEY",
                "api_key_present": True,
                "failure_class": None,
            },
        )
    return CheckResult(
        name="embedding_voyage",
        status=ServiceStatus.MISCONFIGURED,
        message="Voyage API key is missing",
        details={
            "api_key_env": "VOYAGE_API_KEY",
            "api_key_present": False,
            "failure_class": "missing_api_key_env",
        },
        fixes=[
            "Set VOYAGE_API_KEY",
            "Use `op item get` to load the key from 1Password",
        ],
    )


def check_profile_registry(settings: Settings, profile: Optional[str] = None) -> CheckResult:
    """Validate semantic profile registry from effective settings.

    *profile*, if given, is the one to use, so it has to be defined and switched on. Else
    this holds for the default profile.
    """
    try:
        default_profile = settings.get_semantic_default_profile()
        registry = SemanticProfileRegistry.from_raw(
            settings.get_semantic_profiles_config(),
            profile or default_profile,
            tool_version=settings.app_version,
        )
        profile_ids = list(registry.list().keys())
        return CheckResult(
            name="semantic_profiles",
            status=ServiceStatus.READY,
            message="Semantic profile configuration is valid",
            details={
                "default_profile": default_profile,
                "profiles": profile_ids,
                "failure_class": None,
            },
        )
    except Exception as exc:
        return CheckResult(
            name="semantic_profiles",
            status=ServiceStatus.MISCONFIGURED,
            message=f"Semantic profile configuration is invalid: {exc}",
            details={"error": str(exc), "failure_class": "profile_registry_invalid"},
            fixes=[
                "Validate code-index-mcp.profiles.yaml syntax and profile IDs",
                "Validate SEMANTIC_PROFILES_JSON and SEMANTIC_DEFAULT_PROFILE",
            ],
        )


def resolve_profile_registry(
    settings: Settings,
    profile: Optional[str] = None,
) -> Tuple[CheckResult, Optional[SemanticProfileRegistry], Optional[SemanticProfile]]:
    """Return profile validation plus selected semantic profile when possible."""
    profile_check = check_profile_registry(settings, profile)
    if not profile_check.ok:
        return profile_check, None, None

    registry = SemanticProfileRegistry.from_raw(
        settings.get_semantic_profiles_config(),
        profile or settings.get_semantic_default_profile(),
        tool_version=settings.app_version,
    )
    return profile_check, registry, registry.get()


def chat_token_limit(base_url: str, limit: int) -> dict[str, int]:
    """Use OpenAI's current chat parameter while preserving local server compatibility."""
    if base_url.rstrip("/") == "https://api.openai.com/v1":
        return {"max_completion_tokens": limit}
    return {"max_tokens": limit}


def check_enrichment_chat(
    *,
    base_url: str,
    model: str,
    api_key_env: str,
    timeout_s: float,
    connection_error: Optional[str] = None,
) -> CheckResult:
    """Send a minimal chat smoke to the enrichment endpoint, if policy permits it.

    *connection_error* says why an earlier check could not connect to the same server.
    Nothing is sent then, because each try can take the whole time limit.
    """
    address = shown_address(base_url)
    key_variable = _shown_variable(api_key_env)

    def denied(reason: str) -> CheckResult:
        return _build_unavailable_result(
            name="enrichment_chat",
            message=reason,
            failure_class="deployment_policy",
            details={"base_url": address, "model": model, "api_key_env": key_variable},
            fixes=[
                "Point the profile's summarization endpoint at a private server, "
                "under a deployment profile which permits learned models",
                "Or select MCP_DEPLOYMENT_PROFILE=commercial with MCP_ALLOW_COMMERCIAL_EGRESS=1",
            ],
        )

    setting = profile_endpoint_setting("SEMANTIC_ENRICHMENT_BASE_URL", "enrichment_api_base")
    if denial := _enrichment_denied(base_url):
        return denied(denial)
    if not base_url:
        return _build_unavailable_result(
            name="enrichment_chat",
            message="The profile names no summary endpoint, so none was asked",
            failure_class="enrichment_endpoint_missing",
            details={"base_url": address, "model": model, "api_key_env": key_variable},
            fixes=["Set summarization.base_url in the profile, or enrichment_api_base in JSON"],
        )
    try:
        # As in the summary writer, a self-hosted endpoint without a key gets a placeholder.
        api_key = endpoint_api_key(base_url, os.getenv(api_key_env), api_key_env)
        require_sendable_key(api_key_env, api_key)
    except ModelEndpointRefused as exc:
        return _refused_result(
            "enrichment_chat",
            str(exc),
            {"base_url": address, "model": model, "api_key_env": key_variable},
        )
    key_present = _key_present(api_key_env)

    if connection_error is None:
        resolution = resolve_enrichment_model(
            base_url=base_url,
            configured_model=model,
            api_key_env=api_key_env,
            timeout_s=timeout_s,
        )
    else:
        resolution = EnrichmentModelResolution(
            configured_model=model,
            effective_model=model,
            resolution_strategy="models_probe_unavailable",
            probe_failure=connection_error,
            probe_unconnected=True,
        )
    effective_model = resolution.effective_model
    if denial := _enrichment_denied(base_url):
        return denied(denial)

    def unreachable(reason: str) -> CheckResult:
        return CheckResult(
            name="enrichment_chat",
            status=ServiceStatus.UNREACHABLE,
            message=f"Enrichment endpoint is not reachable at {address}: {reason}",
            details={
                "base_url": address,
                "model": effective_model,
                "configured_model": model,
                "effective_model": effective_model,
                "api_key_env": key_variable,
                "api_key_present": key_present,
                "error": reason,
                "resolution_strategy": resolution.resolution_strategy,
                "considered_model_ids": resolution.available_models,
                "models_probe_verified": resolution.models_probe_verified,
                "models_probe_failure": resolution.probe_failure,
                "failure_class": "enrichment_endpoint_unreachable",
            },
            fixes=[
                "Start the enrichment proxy or repair its route",
                f"Verify {setting} points at the active OpenAI-compatible chat endpoint",
            ],
        )

    if resolution.probe_unconnected:
        return unreachable(str(resolution.probe_failure))

    try:
        payload = _http_post_json(
            base_url.rstrip("/") + "/chat/completions",
            {
                "model": effective_model,
                "messages": [{"role": "user", "content": "semantic preflight smoke"}],
                **chat_token_limit(base_url, 1),
            },
            setting=setting,
            timeout_s=timeout_s,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        choices = payload.get("choices") or []
        if not isinstance(choices, list) or not choices:
            return _build_unavailable_result(
                name="enrichment_chat",
                message="Enrichment endpoint returned no chat choices",
                failure_class="chat_response_invalid",
                details={
                    "base_url": address,
                    "model": effective_model,
                    "configured_model": model,
                    "effective_model": effective_model,
                    "api_key_env": key_variable,
                    "api_key_present": key_present,
                    "resolution_strategy": resolution.resolution_strategy,
                    "considered_model_ids": resolution.available_models,
                    "models_probe_verified": resolution.models_probe_verified,
                    "models_probe_failure": resolution.probe_failure,
                },
                fixes=[
                    "Verify the enrichment proxy implements OpenAI-compatible chat responses",
                ],
            )
        return CheckResult(
            name="enrichment_chat",
            status=ServiceStatus.READY,
            message="Enrichment chat smoke succeeded",
            details={
                "base_url": address,
                "model": effective_model,
                "configured_model": model,
                "effective_model": effective_model,
                "api_key_env": key_variable,
                "api_key_present": key_present,
                "response_model": payload.get("model"),
                "resolution_strategy": resolution.resolution_strategy,
                "considered_model_ids": resolution.available_models,
                "models_probe_verified": resolution.models_probe_verified,
                "models_probe_failure": resolution.probe_failure,
                "failure_class": None,
            },
        )
    except ModelEndpointRefused as exc:
        return _refused_result(
            "enrichment_chat",
            str(exc),
            {"base_url": address, "model": effective_model, "api_key_env": key_variable},
        )
    except error.HTTPError as exc:
        status_code, body = _read_http_error(exc, api_key, timeout_s=timeout_s)
        failure_class = _detect_model_failure(body) or "enrichment_request_rejected"
        message = (
            "Enrichment endpoint rejected the configured chat model"
            if failure_class == "wrong_chat_model"
            else f"Enrichment endpoint rejected the chat smoke with HTTP {status_code}"
        )
        return CheckResult(
            name="enrichment_chat",
            status=ServiceStatus.MISCONFIGURED,
            message=message,
            details={
                "base_url": address,
                "model": effective_model,
                "configured_model": model,
                "effective_model": effective_model,
                "api_key_env": key_variable,
                "api_key_present": key_present,
                "http_status": status_code,
                "error": body,
                "resolution_strategy": resolution.resolution_strategy,
                "considered_model_ids": resolution.available_models,
                "models_probe_verified": resolution.models_probe_verified,
                "models_probe_failure": resolution.probe_failure,
                "failure_class": failure_class,
            },
            fixes=[
                "Verify the configured enrichment model exists on the target endpoint",
                "Or update SEMANTIC_ENRICHMENT_MODEL / profile metadata to a supported chat model",
            ],
        )
    except _PROBE_ERRORS as exc:
        return unreachable(_unreachable(address, exc))


def check_embedding_smoke(
    *,
    base_url: str,
    model: str,
    api_key_env: str,
    expected_dimension: int,
    timeout_s: float,
) -> CheckResult:
    """Send an embedding smoke and verify vector length."""
    address = shown_address(base_url)
    key_variable = _shown_variable(api_key_env)
    details = {"base_url": address, "model": model, "api_key_env": key_variable}
    setting = profile_endpoint_setting("SEMANTIC_EMBEDDING_BASE_URL", "the embedding address")
    if not learned_models_allowed():
        return _refused_result(
            "embedding_vector", "Deployment profile forbids learned models", details
        )
    try:
        # As in the indexer, a self-hosted endpoint without a key gets a placeholder.
        api_key = permitted_api_key(
            base_url,
            os.getenv(api_key_env),
            api_key_env,
            setting,
        )
        require_sendable_key(api_key_env, api_key)
    except ModelEndpointRefused as exc:
        return _refused_result("embedding_vector", str(exc), details)
    key_present = _key_present(api_key_env)

    try:
        payload = _http_post_json(
            base_url.rstrip("/") + "/embeddings",
            {
                "model": model,
                "input": ["semantic preflight smoke"],
            },
            setting=setting,
            timeout_s=timeout_s,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        data = payload.get("data") or []
        if not isinstance(data, list) or not data:
            return _build_unavailable_result(
                name="embedding_vector",
                message="Embedding endpoint returned no vectors",
                failure_class="embedding_response_invalid",
                details={
                    "base_url": address,
                    "model": model,
                    "api_key_env": key_variable,
                    "api_key_present": key_present,
                    "expected_dimension": expected_dimension,
                },
                fixes=[
                    "Verify the embedding endpoint implements OpenAI-compatible embeddings responses",
                ],
            )
        embedding = data[0].get("embedding") if isinstance(data[0], dict) else None
        actual_dimension = len(embedding) if isinstance(embedding, list) else None
        if actual_dimension != expected_dimension:
            return CheckResult(
                name="embedding_vector",
                status=ServiceStatus.MISCONFIGURED,
                message=(
                    "Embedding dimension mismatch: "
                    f"expected {expected_dimension}, got {actual_dimension}"
                ),
                details={
                    "base_url": address,
                    "model": model,
                    "api_key_env": key_variable,
                    "api_key_present": key_present,
                    "expected_dimension": expected_dimension,
                    "actual_dimension": actual_dimension,
                    "failure_class": "embedding_dimension_mismatch",
                },
                fixes=[
                    "Point the profile at an embedding model with the expected vector dimension",
                    "Or update the semantic profile vector_dimension to match the model you intend to use",
                ],
            )
        return CheckResult(
            name="embedding_vector",
            status=ServiceStatus.READY,
            message="Embedding smoke succeeded",
            details={
                "base_url": address,
                "model": model,
                "api_key_env": key_variable,
                "api_key_present": key_present,
                "expected_dimension": expected_dimension,
                "actual_dimension": actual_dimension,
                "failure_class": None,
            },
        )
    except ModelEndpointRefused as exc:
        return _refused_result("embedding_vector", str(exc), details)
    except error.HTTPError as exc:
        status_code, body = _read_http_error(exc, api_key, timeout_s=timeout_s)
        return CheckResult(
            name="embedding_vector",
            status=ServiceStatus.MISCONFIGURED,
            message=f"Embedding endpoint rejected the smoke request with HTTP {status_code}",
            details={
                "base_url": address,
                "model": model,
                "api_key_env": key_variable,
                "api_key_present": key_present,
                "expected_dimension": expected_dimension,
                "http_status": status_code,
                "error": body,
                "failure_class": "embedding_request_rejected",
            },
            fixes=[
                "Verify the configured embedding model and endpoint route",
                "Confirm the endpoint accepts OpenAI-compatible embedding requests",
            ],
        )
    except _PROBE_ERRORS as exc:
        reason = _unreachable(address, exc)
        return CheckResult(
            name="embedding_vector",
            status=ServiceStatus.UNREACHABLE,
            message=f"Embedding endpoint is not reachable at {address}: {reason}",
            details={
                "base_url": address,
                "model": model,
                "api_key_env": key_variable,
                "api_key_present": key_present,
                "expected_dimension": expected_dimension,
                "error": reason,
                "connection_failed": _not_connected(exc),
                "failure_class": "embedding_endpoint_unreachable",
            },
            fixes=[
                "Start the embedding endpoint or repair its route",
                f"Verify {setting} points at the active embeddings endpoint",
            ],
        )


def check_qdrant_collection(
    *,
    qdrant_url: str,
    collection_name: str,
    expected_dimension: int,
    expected_distance: str,
    timeout_s: float,
    namespace_resolver: Optional[SemanticNamespaceResolver] = None,
) -> CheckResult:
    """Validate Qdrant collection identity and vector shape without mutating it."""
    address = shown_address(qdrant_url)
    resolver = namespace_resolver or SemanticNamespaceResolver()
    normalized_collection = resolver.normalize_collection_name(collection_name)
    try:
        headers = _qdrant_auth_headers()
    except QdrantAuthConfigError as exc:
        return CheckResult(
            name="qdrant_collection",
            status=ServiceStatus.MISCONFIGURED,
            message=str(exc),
            details={
                "qdrant_url": address,
                "collection_name": collection_name,
                "normalized_collection_name": normalized_collection,
                "failure_class": "qdrant_api_key_missing",
            },
            fixes=[_QDRANT_API_KEY_FIX],
        )
    except ModelEndpointRefused as exc:
        return _refused_result(
            "qdrant_collection",
            str(exc),
            {"qdrant_url": address, "collection_name": collection_name},
        )
    try:
        payload = _http_get_json(
            qdrant_url.rstrip("/") + f"/collections/{collection_name}",
            timeout_s=timeout_s,
            headers=headers,
            setting="QDRANT_URL",
        )
        vectors = _section(payload, "result", "config", "params", "vectors") or {}
        if isinstance(vectors, dict) and "size" not in vectors and len(vectors) == 1:
            vectors = next(iter(vectors.values()))

        actual_dimension = vectors.get("size") if isinstance(vectors, dict) else None
        actual_distance = (
            resolver.normalize_distance_metric(vectors.get("distance"))
            if isinstance(vectors, dict)
            else None
        )
        if (
            actual_dimension != expected_dimension
            or actual_distance != resolver.normalize_distance_metric(expected_distance)
        ):
            return CheckResult(
                name="qdrant_collection",
                status=ServiceStatus.MISCONFIGURED,
                message="Qdrant collection shape does not match the active profile",
                details={
                    "qdrant_url": address,
                    "collection_name": collection_name,
                    "normalized_collection_name": normalized_collection,
                    "expected_dimension": expected_dimension,
                    "actual_dimension": actual_dimension,
                    "expected_distance_metric": resolver.normalize_distance_metric(
                        expected_distance
                    ),
                    "actual_distance_metric": actual_distance,
                    "failure_class": "collection_shape_mismatch",
                },
                fixes=[
                    "Rebuild or recreate the semantic collection with the active profile settings",
                    "Confirm the selected profile targets the intended collection namespace",
                ],
            )
        return CheckResult(
            name="qdrant_collection",
            status=ServiceStatus.READY,
            message="Qdrant collection matches the active profile",
            details={
                "qdrant_url": address,
                "collection_name": collection_name,
                "normalized_collection_name": normalized_collection,
                "expected_dimension": expected_dimension,
                "actual_dimension": actual_dimension,
                "expected_distance_metric": resolver.normalize_distance_metric(expected_distance),
                "actual_distance_metric": actual_distance,
                "failure_class": None,
            },
        )
    except ModelEndpointRefused as exc:
        return _refused_result(
            "qdrant_collection",
            str(exc),
            {"qdrant_url": address, "collection_name": collection_name},
        )
    except error.HTTPError as exc:
        status_code, body = _read_http_error(exc, headers.get("api-key"), timeout_s=timeout_s)
        if status_code == 404:
            return CheckResult(
                name="qdrant_collection",
                status=ServiceStatus.MISCONFIGURED,
                message="Qdrant collection is missing for the active semantic profile",
                details={
                    "qdrant_url": address,
                    "collection_name": collection_name,
                    "normalized_collection_name": normalized_collection,
                    "expected_dimension": expected_dimension,
                    "expected_distance_metric": resolver.normalize_distance_metric(
                        expected_distance
                    ),
                    "http_status": status_code,
                    "error": body,
                    "failure_class": "collection_missing",
                },
                fixes=[
                    "Create or hydrate the expected semantic collection before vector writes",
                    "Confirm the selected profile namespace resolves to the intended collection",
                ],
            )
        return CheckResult(
            name="qdrant_collection",
            status=ServiceStatus.UNREACHABLE,
            message=f"Qdrant collection probe failed with HTTP {status_code}",
            details={
                "qdrant_url": address,
                "collection_name": collection_name,
                "normalized_collection_name": normalized_collection,
                "http_status": status_code,
                "error": body,
                "failure_class": "qdrant_unreachable",
            },
            fixes=[
                "Check Qdrant server health and permissions",
                "Retry once the Qdrant API is reachable",
            ],
        )
    except _PROBE_ERRORS as exc:
        reason = _unreachable(address, exc)
        return CheckResult(
            name="qdrant_collection",
            status=ServiceStatus.UNREACHABLE,
            message=f"Qdrant collection is not reachable at {address}: {reason}",
            details={
                "qdrant_url": address,
                "collection_name": collection_name,
                "normalized_collection_name": normalized_collection,
                "error": reason,
                "failure_class": "qdrant_unreachable",
            },
            fixes=[
                "Run setup semantic to auto-start local Qdrant via Docker",
                "Or set QDRANT_URL to a reachable server endpoint",
            ],
        )


def _disabled_report(strict: bool) -> SemanticPreflightReport:
    disabled = CheckResult(
        name="semantic",
        status=ServiceStatus.DISABLED,
        message="Semantic search is disabled (SEMANTIC_SEARCH_ENABLED=false)",
    )
    blocker = SemanticWriteBlocker(
        code="semantic_disabled",
        message="Semantic vector writes are disabled until semantic search is enabled.",
        failing_checks=[
            {
                "name": "semantic",
                "status": disabled.status.value,
                "message": disabled.message,
                "failure_class": "semantic_disabled",
            }
        ],
        remediation=["Enable SEMANTIC_SEARCH_ENABLED=true to initialize semantic search"],
        can_write_semantic_vectors=False,
    )
    return SemanticPreflightReport(
        overall_ready=False,
        strict_mode=strict,
        qdrant=disabled,
        embedding=disabled,
        profiles=disabled,
        enrichment=disabled,
        collection=disabled,
        can_write_semantic_vectors=False,
        blocker=blocker,
        warnings=["Enable SEMANTIC_SEARCH_ENABLED=true to initialize semantic search"],
        effective_config={
            "semantic_enabled": False,
            "strict_mode": strict,
        },
    )


def _build_semantic_write_blocker(checks: List[CheckResult]) -> Optional[SemanticWriteBlocker]:
    failing_checks = [check for check in checks if not check.ok]
    if not failing_checks:
        return None

    primary = failing_checks[0]
    failing_payload = [
        {
            "name": check.name,
            "status": check.status.value,
            "message": check.message,
            "failure_class": check.details.get("failure_class"),
        }
        for check in failing_checks
    ]
    remediation: List[str] = []
    seen = set()
    for check in failing_checks:
        for fix in check.fixes:
            if fix not in seen:
                remediation.append(fix)
                seen.add(fix)
    blocker_code = str(primary.details.get("failure_class") or primary.status.value)
    return SemanticWriteBlocker(
        code=blocker_code,
        message=primary.message,
        failing_checks=failing_payload,
        remediation=remediation,
        can_write_semantic_vectors=False,
    )


def summarize_collection_bootstrap(
    preflight: Dict[str, Any],
    *,
    dry_run: bool = False,
) -> CollectionBootstrapResult:
    """Derive operator-facing collection bootstrap state from preflight."""
    effective = preflight.get("effective_config") or {}
    collection_name = effective.get("collection_name")
    normalized_collection_name = effective.get("normalized_collection_name")
    profile_id = effective.get("selected_profile")
    qdrant_url = effective.get("qdrant_url")
    expected_dimension = effective.get("vector_dimension")
    expected_distance_metric = effective.get("distance_metric")
    blocker = preflight.get("blocker") or {}

    if preflight.get("can_write_semantic_vectors"):
        return CollectionBootstrapResult(
            status="reused",
            message="Active semantic collection already matches the selected profile",
            profile_id=profile_id,
            collection_name=collection_name,
            normalized_collection_name=normalized_collection_name,
            qdrant_url=qdrant_url,
            expected_dimension=expected_dimension,
            expected_distance_metric=expected_distance_metric,
            blocker=None,
        )

    if blocker.get("code") == "collection_missing":
        return CollectionBootstrapResult(
            status="dry_run" if dry_run else "blocked",
            message=(
                "Dry run: active semantic collection would be created before vector writes"
                if dry_run
                else "Active semantic collection is missing and semantic writes remain blocked"
            ),
            profile_id=profile_id,
            collection_name=collection_name,
            normalized_collection_name=normalized_collection_name,
            qdrant_url=qdrant_url,
            expected_dimension=expected_dimension,
            expected_distance_metric=expected_distance_metric,
            blocker=dict(blocker),
        )

    return CollectionBootstrapResult(
        status="blocked",
        message="Collection bootstrap is not available for the current semantic blocker",
        profile_id=profile_id,
        collection_name=collection_name,
        normalized_collection_name=normalized_collection_name,
        qdrant_url=qdrant_url,
        expected_dimension=expected_dimension,
        expected_distance_metric=expected_distance_metric,
        blocker=dict(blocker) if blocker else None,
    )


def _qdrant_url(settings: Settings) -> str:
    """Return the Qdrant address; the index ignores spaces around it too."""
    default = f"http://{settings.qdrant_host}:{settings.qdrant_port}"
    return os.getenv("QDRANT_URL", default).strip()


def bootstrap_active_profile_collection(
    *,
    settings: Settings,
    profile: Optional[str] = None,
    timeout_s: Optional[float] = None,
) -> CollectionBootstrapResult:
    """Create the active-profile collection when the only blocker is missing collection."""
    timeout = float(
        timeout_s if timeout_s is not None else settings.semantic_preflight_timeout_seconds
    )
    namespace_resolver = SemanticNamespaceResolver()
    profile_check, _, selected_profile = resolve_profile_registry(settings, profile=profile)
    selected_profile_id = (
        selected_profile.profile_id
        if selected_profile
        else profile or settings.semantic_default_profile
    )
    qdrant_url = _qdrant_url(settings)
    address = shown_address(qdrant_url)

    if not profile_check.ok or selected_profile is None:
        blocker = _build_semantic_write_blocker([profile_check])
        return CollectionBootstrapResult(
            status="blocked",
            message="Semantic profile configuration must validate before collection bootstrap",
            profile_id=selected_profile_id,
            collection_name=None,
            normalized_collection_name=None,
            qdrant_url=address,
            expected_dimension=None,
            expected_distance_metric=None,
            blocker=None if blocker is None else blocker.to_dict(),
        )

    collection_name = str(
        (selected_profile.build_metadata or {}).get("collection_name")
        or settings.semantic_collection_name
    )
    normalized_collection_name = namespace_resolver.normalize_collection_name(collection_name)
    vector_dimension = int(selected_profile.vector_dimension)
    distance_metric = namespace_resolver.normalize_distance_metric(selected_profile.distance_metric)

    qdrant_check = check_qdrant(qdrant_url, timeout_s=timeout)
    if not qdrant_check.ok:
        blocker = _build_semantic_write_blocker([qdrant_check])
        return CollectionBootstrapResult(
            status="blocked",
            message="Qdrant must be reachable before collection bootstrap can run",
            profile_id=selected_profile.profile_id,
            collection_name=collection_name,
            normalized_collection_name=normalized_collection_name,
            qdrant_url=address,
            expected_dimension=vector_dimension,
            expected_distance_metric=distance_metric,
            blocker=None if blocker is None else blocker.to_dict(),
        )

    from qdrant_client import QdrantClient

    from mcp_server.utils.semantic_indexer import ensure_qdrant_collection

    try:
        client = QdrantClient(
            url=qdrant_url, api_key=resolve_qdrant_server_api_key(), timeout=timeout
        )
        ensure_result = ensure_qdrant_collection(
            client,
            collection_name=collection_name,
            expected_dimension=vector_dimension,
            distance_metric=distance_metric,
            allow_recreate=False,
        )
    except Exception as exc:
        reason = _without_key(str(exc), os.getenv("QDRANT_API_KEY"))
        return CollectionBootstrapResult(
            status="blocked",
            message=f"Failed to bootstrap the active semantic collection: {reason}",
            profile_id=selected_profile.profile_id,
            collection_name=collection_name,
            normalized_collection_name=normalized_collection_name,
            qdrant_url=address,
            expected_dimension=vector_dimension,
            expected_distance_metric=distance_metric,
            blocker={
                "code": "collection_bootstrap_failed",
                "message": f"Failed to bootstrap the active semantic collection: {reason}",
            },
        )

    if ensure_result.status == "blocked":
        return CollectionBootstrapResult(
            status="blocked",
            message="Qdrant collection shape does not match the active semantic profile",
            profile_id=selected_profile.profile_id,
            collection_name=collection_name,
            normalized_collection_name=normalized_collection_name,
            qdrant_url=address,
            expected_dimension=vector_dimension,
            expected_distance_metric=distance_metric,
            blocker={
                "code": "collection_shape_mismatch",
                "message": "Qdrant collection shape does not match the active semantic profile",
                "actual_dimension": ensure_result.actual_dimension,
                "actual_distance_metric": ensure_result.actual_distance_metric,
            },
        )

    return CollectionBootstrapResult(
        status=ensure_result.status,
        message=(
            "Created the active semantic collection for the selected profile"
            if ensure_result.status == "created"
            else "Reused the existing active semantic collection for the selected profile"
        ),
        profile_id=selected_profile.profile_id,
        collection_name=collection_name,
        normalized_collection_name=normalized_collection_name,
        qdrant_url=address,
        expected_dimension=vector_dimension,
        expected_distance_metric=distance_metric,
        blocker=None,
    )


def run_semantic_preflight(
    settings: Settings,
    profile: Optional[str] = None,
    strict: bool = False,
    timeout_s: Optional[float] = None,
    previous: Optional[SemanticPreflightReport] = None,
) -> SemanticPreflightReport:
    """Run semantic preflight checks and return structured report.

    With *previous*, a report for the same settings, only Qdrant is asked again. The model
    checks are taken from that report.
    """
    timeout = float(
        timeout_s if timeout_s is not None else settings.semantic_preflight_timeout_seconds
    )
    if not settings.semantic_search_enabled:
        return _disabled_report(strict)

    profile_check, _, selected_profile = resolve_profile_registry(settings, profile=profile)
    namespace_resolver = SemanticNamespaceResolver()

    qdrant_url = _qdrant_url(settings)
    address = shown_address(qdrant_url)
    selected_profile_id = (
        selected_profile.profile_id
        if selected_profile
        else profile or settings.semantic_default_profile
    )
    provider = ""
    embedding_base = ""
    embedding_model = ""
    embedding_api_key_env = "OPENAI_API_KEY"
    embedding_refusal = None
    enrichment_base = ""
    enrichment_model = ""
    enrichment_api_key_env = "OPENAI_API_KEY"
    collection_name = settings.semantic_collection_name
    vector_dimension = None
    distance_metric = None

    if selected_profile is not None:
        provider = str(selected_profile.provider).lower()
        build_metadata = selected_profile.build_metadata or {}
        try:  # The same choice as in the indexer.
            embedding_address, key_env = embedding_endpoint(build_metadata)
            embedding_base = embedding_address or fallback_embedding_address(
                key_env, settings.openai_api_base
            )
        except ModelEndpointRefused as exc:
            key_env = None
            embedding_refusal = str(exc)
        embedding_model = str(
            build_metadata.get("embedding_model_name") or selected_profile.model_name
        )
        embedding_api_key_env = key_env or "OPENAI_API_KEY"
        enrichment_model = str(build_metadata.get("enrichment_model_name") or "")
        # The summary writer builds its request from the same settings, so both send one key
        # to one address. Without an address there is no endpoint to ask.
        summaries = settings.get_profile_summarization_config(selected_profile.profile_id)
        enrichment_base = str(summaries.get("base_url") or "")
        enrichment_api_key_env = str(summaries.get("api_key_env") or "OPENAI_API_KEY")
        collection_name = str(
            build_metadata.get("collection_name") or settings.semantic_collection_name
        )
        vector_dimension = int(selected_profile.vector_dimension)
        distance_metric = str(selected_profile.distance_metric)

    if not profile_check.ok or selected_profile is None:
        enrichment_check = _build_unavailable_result(
            name="enrichment_chat",
            message="Enrichment chat smoke is unavailable until semantic profiles validate",
            failure_class="profile_registry_invalid",
            fixes=["Repair semantic profile configuration before re-running preflight"],
        )
        embedding_check = _build_unavailable_result(
            name="embedding_vector",
            message="Embedding smoke is unavailable until semantic profiles validate",
            failure_class="profile_registry_invalid",
            fixes=["Repair semantic profile configuration before re-running preflight"],
        )
        qdrant_check = check_qdrant(qdrant_url, timeout_s=timeout)
        collection_check = _build_unavailable_result(
            name="qdrant_collection",
            message="Qdrant collection validation is unavailable until semantic profiles validate",
            failure_class="profile_registry_invalid",
            fixes=["Repair semantic profile configuration before re-running preflight"],
        )
    else:
        if previous is not None:
            embedding_check, enrichment_check = previous.embedding, previous.enrichment
        else:
            if provider not in {
                "openai_compatible",
                "openai-compatible",
                "openai",
                "qwen",
                "vllm",
            }:
                embedding_check = check_voyage_key_present()
            elif embedding_refusal:
                embedding_check = _refused_result("embedding_vector", embedding_refusal, {})
            else:
                embedding_check = check_embedding_smoke(
                    base_url=embedding_base,
                    model=embedding_model,
                    api_key_env=embedding_api_key_env,
                    expected_dimension=int(vector_dimension or 0),
                    timeout_s=timeout,
                )

            connection_error = None
            if embedding_check.details.get("connection_failed") and _same_server(
                embedding_base, enrichment_base
            ):
                connection_error = str(embedding_check.details["error"])
            if refused := summaries.get("profile_off"):
                enrichment_check = _refused_result("enrichment_chat", refused, {})
            elif switched_off := summaries_off_reason(
                {**summaries, "profile_id": selected_profile.profile_id}
            ):
                enrichment_check = CheckResult(
                    name="enrichment_chat",
                    status=ServiceStatus.DISABLED,
                    message=switched_off,
                    details={"failure_class": "summaries_disabled_by_profile"},
                    fixes=[
                        "Set summarization.enabled to true in the profile, or set "
                        "SEMANTIC_SEARCH_ENABLED=false to use text search only"
                    ],
                )
            else:
                enrichment_check = check_enrichment_chat(
                    base_url=enrichment_base,
                    model=enrichment_model,
                    api_key_env=enrichment_api_key_env,
                    timeout_s=timeout,
                    connection_error=connection_error,
                )
        qdrant_check = check_qdrant(qdrant_url, timeout_s=timeout)
        if qdrant_check.ok:
            collection_check = check_qdrant_collection(
                qdrant_url=qdrant_url,
                collection_name=collection_name,
                expected_dimension=int(vector_dimension or 0),
                expected_distance=str(distance_metric or "cosine"),
                timeout_s=timeout,
                namespace_resolver=namespace_resolver,
            )
        else:
            collection_check = CheckResult(
                name="qdrant_collection",
                status=ServiceStatus.UNREACHABLE,
                message="Qdrant collection validation skipped because Qdrant is unreachable",
                details={
                    "qdrant_url": address,
                    "collection_name": collection_name,
                    "normalized_collection_name": namespace_resolver.normalize_collection_name(
                        collection_name
                    ),
                    "failure_class": "qdrant_unreachable",
                },
                fixes=list(qdrant_check.fixes),
            )

    checks = [profile_check, enrichment_check, embedding_check, qdrant_check, collection_check]
    blocker = _build_semantic_write_blocker(checks)
    can_write_semantic_vectors = blocker is None
    warnings: List[str] = [check.message for check in checks if not check.ok]

    try:
        import flashrank  # noqa: F401
    except ImportError:
        warnings.append(
            "flashrank not installed — reranking disabled. "
            "Install with: pip install 'index-it-mcp[rerank]'"
        )

    if strict and not can_write_semantic_vectors:
        warnings.append("Strict semantic mode enabled: semantic vector writes remain fail-closed")

    return SemanticPreflightReport(
        overall_ready=all(check.ok for check in checks),
        strict_mode=strict,
        qdrant=qdrant_check,
        embedding=embedding_check,
        profiles=profile_check,
        enrichment=enrichment_check,
        collection=collection_check,
        can_write_semantic_vectors=can_write_semantic_vectors,
        blocker=blocker,
        warnings=warnings,
        effective_config={
            "semantic_enabled": settings.semantic_search_enabled,
            "selected_profile": selected_profile_id,
            "provider": provider,
            "qdrant_url": address,
            "vector_dimension": vector_dimension,
            "distance_metric": namespace_resolver.normalize_distance_metric(distance_metric),
            "collection_name": collection_name,
            "normalized_collection_name": namespace_resolver.normalize_collection_name(
                collection_name
            ),
            "embedding": {
                "base_url": shown_address(embedding_base),
                "model": embedding_model,
                "api_key_env": _shown_variable(embedding_api_key_env),
                "api_key_present": _key_present(embedding_api_key_env),
            },
            "enrichment": {
                "base_url": shown_address(enrichment_base),
                "model": enrichment_check.details.get("configured_model", enrichment_model),
                "configured_model": enrichment_check.details.get(
                    "configured_model", enrichment_model
                ),
                "effective_model": enrichment_check.details.get(
                    "effective_model", enrichment_model
                ),
                "resolution_strategy": enrichment_check.details.get("resolution_strategy"),
                "considered_model_ids": enrichment_check.details.get("considered_model_ids", []),
                "models_probe_verified": enrichment_check.details.get(
                    "models_probe_verified", False
                ),
                "api_key_env": _shown_variable(enrichment_api_key_env),
                "api_key_present": _key_present(enrichment_api_key_env),
            },
            "autostart_qdrant": settings.semantic_autostart_qdrant,
            "strict_mode": strict,
            "timeout_seconds": timeout,
        },
    )
