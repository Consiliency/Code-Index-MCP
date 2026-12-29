"""
Comprehensive settings management for production deployments.
"""

import ipaddress
import json
import os
import re
import secrets
import socket
from dataclasses import dataclass
from enum import Enum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlparse, urlsplit

import yaml
from pydantic import BaseModel, Field, model_validator, validator

from .env_vars import QdrantAuthConfigError
from .environment import (
    ACTIVE_PROFILE_ENV,
    LEXICAL_ONLY_PROFILE,
    Environment,
    deployment_profile_name,
    get_env_var,
    get_environment,
    is_production,
    load_local_env_files,
    prefixed_env_value,
)


def _supported_index_schema() -> str:
    """The SQLite schema version this code writes and exports."""
    from mcp_server.storage.sqlite_store import SQLiteStore

    return str(SQLiteStore.SCHEMA_VERSION)


def _find_profiles_yaml() -> Optional[str]:
    """Return the first existing code-index-mcp.profiles.yaml path.

    Search order:
    1. MCP_PROFILES_PATH env var (explicit override)
    2. CWD/code-index-mcp.profiles.yaml (per-repo override)
    3. <package-root>/code-index-mcp.profiles.yaml (server installation fallback)
    """
    env_path = os.getenv("MCP_PROFILES_PATH")
    if env_path:
        if not Path(env_path).is_file():
            raise FileNotFoundError("MCP_PROFILES_PATH does not name an existing file")
        return env_path
    cwd_path = Path.cwd() / "code-index-mcp.profiles.yaml"
    if cwd_path.exists():
        return str(cwd_path)
    pkg_path = Path(__file__).parent.parent.parent / "code-index-mcp.profiles.yaml"
    if pkg_path.exists():
        return str(pkg_path)
    return None


def summary_call_limit_hint(settings: Any, profile_id: Optional[str]) -> str:
    """Name the setting that raises the summary call limit for *profile_id*."""
    section = f"profiles.{profile_id}.summarization"
    if getattr(settings, "semantic_profiles_json", None):
        # The profile file is not read while this variable is set.
        return (
            "define the profile in a profile file instead of SEMANTIC_PROFILES_JSON, "
            f"which cannot set this limit, and set `timeout_s` under {section} there"
        )
    if _find_profiles_yaml() is None:  # An installed package does not include one.
        return (
            "copy code-index-mcp.profiles.yaml from the Code-Index-MCP repository, set "
            "MCP_PROFILES_PATH to the copy and raise `timeout_s` there (no profile file is "
            'in use; read "Large First Semantic Build" first)'
        )
    config = settings.get_profile_summarization_config(profile_id)
    if config.get("call_timeout_s") is not None:
        # The HTTP client keeps its own limit, which comes from timeout_s.
        return (
            f"raise both `call_timeout_s` and `timeout_s` under {section} in the profile file "
            "(the limits are 3 x call_timeout_s in total and 3 x timeout_s per request)"
        )
    return (
        f"raise `timeout_s` under {section} in the profile file "
        "(the limit is 3 x timeout_s, at least 15 seconds)"
    )


#: Used when neither the profile nor a variable names an address.
DEFAULT_EMBEDDING_ADDRESS = "http://localhost:8001/v1"
DEFAULT_SUMMARY_ADDRESS = "http://ai:8002/v1"
DEFAULT_SEMANTIC_PROFILE = "oss_high"


def _expand_env_vars(value: str, *, empty_is_unset: bool = False) -> str:
    """Expand ${VAR} and ${VAR:default} patterns in *value* using os.environ.

    With *empty_is_unset*, an empty variable gives the default. That is right for an
    address, but not for a switch: an empty value never switches anything on.
    """

    def _replace(m: re.Match) -> str:
        var, _, default = m.group(1).partition(":")
        found = os.environ.get(var, default)
        return default if empty_is_unset and not found.strip() else found

    return re.sub(r"\$\{([^}]+)\}", _replace, value)


def _switched_on(value: Any) -> bool:
    """Read the ``enabled`` key of a profile or of its ``summarization`` section.

    A missing value means on. One that is not understood means off, because only the other
    way sends source code to a model.
    """
    return value is None or _env_truthy(_expand_env_vars(str(value)))


def profiles_with_switches_on(profiles: Mapping[str, Any]) -> Dict[str, Any]:
    """Return the profile settings with every switch that is off set to true.

    Before switches had an effect, they were part of the identity of vectors.
    """
    result: Dict[str, Any] = {}
    for profile_id, profile in profiles.items():
        if isinstance(profile, Mapping):
            profile = dict(profile)
            section = profile.get("summarization")
            if isinstance(section, Mapping) and not _switched_on(section.get("enabled")):
                profile["summarization"] = {**section, "enabled": True}
            if not _switched_on(profile.get("enabled")):
                profile["enabled"] = True
        result[profile_id] = profile
    return result


def profiles_without_switches(profiles: Mapping[str, Any]) -> Dict[str, Any]:
    """Return the profile settings without the switches of a profile and of its summaries.

    What is left decides how vectors are made. The switches only decide whether.
    """
    kept: Dict[str, Any] = {}
    for profile_id, profile in profiles.items():
        if isinstance(profile, Mapping):
            section = profile.get("summarization")
            profile = {
                key: value
                for key, value in profile.items()
                if key not in ("enabled", "summarization")
            }
            if isinstance(section, Mapping):  # A plain value is nothing but a switch.
                section = {key: value for key, value in section.items() if key != "enabled"}
                if section:
                    profile["summarization"] = section
        kept[profile_id] = profile
    return kept


def _read_profiles(handle: Any) -> Any:
    """Read a profile file with every profile ID as text, also one that YAML reads as a number.

    IDs that are the same text are refused, because only one of the profiles could be used.
    """
    loader = yaml.SafeLoader(handle)
    try:
        node = loader.get_single_node()
        if node is None:
            return {}
        if isinstance(node, yaml.MappingNode):
            for key, profiles in node.value:
                if key.value != "profiles" or not isinstance(profiles, yaml.MappingNode):
                    continue
                seen: Dict[str, str] = {}
                for position, (name, profile) in enumerate(profiles.value):
                    if name.tag == "tag:yaml.org,2002:merge":
                        continue
                    profile_id = str(loader.construct_object(name, deep=True))
                    if profile_id in seen:
                        raise ValueError(
                            f"Two semantic profiles have the ID {profile_id!r} (written as "
                            f"{seen[profile_id]!r} and {name.value!r}). Rename one of them"
                        )
                    seen[profile_id] = str(name.value)
                    text = yaml.ScalarNode("tag:yaml.org,2002:str", profile_id)
                    profiles.value[position] = (text, profile)
        payload = loader.construct_document(node) or {}
    finally:
        loader.dispose()
    if isinstance(payload, dict) and isinstance(payload.get("profiles"), dict):
        # Merged entries (``<<``) still have the IDs they were written with.
        payload["profiles"] = {str(key): value for key, value in payload["profiles"].items()}
    return payload


def embedding_endpoint(metadata: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Return the embedding address of a profile and the name of the variable with its key.

    A profile may write both as ``openai_*`` or as ``embedding_*``. The first of these pairs
    with an address counts, and a key named only in the other pair is not sent there.
    """

    def named(setting: str) -> Optional[str]:
        return str(metadata.get(setting) or "").strip() or None

    pairs = [
        (prefix, named(f"{prefix}_api_base"), named(f"{prefix}_api_key_env"))
        for prefix in ("openai", "embedding")
    ]
    keys = [key for _prefix, _address, key in pairs if key]
    for prefix, address, key in pairs:
        if address:
            if keys and not key:
                raise ModelEndpointRefused(
                    f"Name the embedding endpoint's key in {prefix}_api_key_env, beside "
                    f"{prefix}_api_base. The profile names a key only for the other address "
                    "setting, so nothing was sent."
                )
            return address, key
    for prefix, _address, _key in pairs:
        if f"{prefix}_api_base" in metadata:
            setting = profile_endpoint_setting(
                "serving.vllm.base_url in the profile file or SEMANTIC_EMBEDDING_BASE_URL",
                f"{prefix}_api_base",
            )
            raise ModelEndpointRefused(
                "The profile names a blank embedding address, so nothing was sent. "
                f"Set {setting}, or remove the blank field."
            )
    return None, keys[0] if keys else None


def fallback_embedding_address(
    api_key_env: Optional[str] = None, configured: Optional[str] = None
) -> str:
    """Return the embedding address for a profile that names none.

    That is ``OPENAI_API_BASE`` (or *configured*, if a caller chose another one), then
    ``OPENAI_BASE_URL``, then a server on this machine. ``OPENAI_BASE_URL`` belongs to
    ``OPENAI_API_KEY``, so a key that the profile names itself is not sent there.
    """
    legacy = get_env_var("OPENAI_API_BASE")
    if configured and (legacy or configured != DEFAULT_EMBEDDING_ADDRESS):
        legacy = configured  # The default alone does not say that someone chose it.
    if legacy and legacy.strip():
        return legacy
    general = os.environ.get("OPENAI_BASE_URL")
    if not general or not general.strip():
        return DEFAULT_EMBEDDING_ADDRESS
    if api_key_env and api_key_env != "OPENAI_API_KEY":
        setting = profile_endpoint_setting("SEMANTIC_EMBEDDING_BASE_URL", "openai_api_base")
        raise ModelEndpointRefused(
            "The profile names an embedding key but no address, and a key is not sent to an "
            f"address that only OPENAI_BASE_URL names. Set {setting} beside the key, or set "
            "OPENAI_API_BASE."
        )
    return general


def profile_off_reason(profile_id: str, profile: Mapping[str, Any]) -> Optional[str]:
    """Say why nothing may be sent for the semantic profile: it is off or incomplete."""
    if _switched_on(profile.get("enabled")):
        return profile.get("unusable")
    return (
        f"Semantic profile {profile_id!r} is switched off (enabled), so no code goes to its "
        "models. Set it to true, or name another profile in SEMANTIC_DEFAULT_PROFILE."
    )


def _missing_provider(profile_id: str, config: Mapping[str, Any]) -> Optional[str]:
    """Refuse a profile of a file whose provider would have to be guessed.

    Without a ``provider`` line it is Voyage, but not for a profile with its own server.
    """
    if str(config.get("provider") or "").strip():
        return None
    serving = config.get("serving")
    servers = [
        f"serving.{name}.base_url"
        for name, server in (serving.items() if isinstance(serving, Mapping) else ())
        if isinstance(server, Mapping) and "base_url" in server
    ]
    if not servers and "provider" not in config:
        return None
    used = "serving.vllm.base_url"  # The only one that is read.
    if used in servers or not servers:
        names = f"names a server ({used}) but no provider" if servers else "has a blank provider"
        advice = "Set provider, for example to openai_compatible for your own server or to voyage."
    else:
        names = f"names a server ({servers[0]}) but no provider"
        advice = (
            f"Only {used} is used: for your own server, enter its OpenAI-compatible address "
            "there and set provider to openai_compatible."
        )
    return f"Semantic profile {profile_id!r} {names}, so nothing was sent. {advice}"


def _blank_summary_address(profile_id: str, setting: str) -> str:
    return (
        f"Semantic profile {profile_id!r} names a blank summary address, so no code goes to a "
        f"summary model. Set {setting}, or remove the blank field."
    )


def summaries_off_reason(config: Mapping[str, Any]) -> Optional[str]:
    """Say that the profile switches summaries off and what follows from it, if it does."""
    if _switched_on(config.get("enabled")):
        return None
    return config.get("profile_off") or (
        f"Profile {config.get('profile_id') or 'in use'!r} switches summaries off "
        "(summarization.enabled), so no code goes to a summary model. Semantic indexing needs "
        "a summary of every chunk; set it to true to build one."
    )


def _resolve_semantic_base_url(
    section: Mapping[str, Any],
    *,
    primary_env: str,
    legacy_env: str,
    fallback: Optional[str],
    for_identity: bool = False,
) -> str:
    """Return the address of a profile section: a variable, its ``base_url`` or *fallback*.

    An empty variable counts as unset. A ``base_url`` that is there but blank gives ``""``,
    which the caller refuses. *for_identity* gives the value that existing vectors have in
    their identity. Nothing is sent there.
    """
    for variable in (primary_env, legacy_env):
        value = os.environ.get(variable)
        if value and (for_identity or value.strip()):
            return value
    configured = section.get("base_url")
    if for_identity:
        return _expand_env_vars(str(configured or fallback or ""))
    if "base_url" not in section:
        return str(fallback or "")
    address = _expand_env_vars(str(configured or ""), empty_is_unset=True)
    return address if address.strip() else ""


class DatabaseSettings(BaseModel):
    """Database configuration settings."""

    # Connection settings
    url: str = Field(default="sqlite:///./code_index.db", description="Database connection URL")
    pool_size: int = Field(default=10, ge=1, le=100)
    max_overflow: int = Field(default=20, ge=0, le=100)
    pool_timeout: int = Field(default=30, ge=1, le=300)
    pool_recycle: int = Field(default=3600, ge=300, le=86400)

    # SQLite specific settings
    sqlite_timeout: int = Field(default=20, ge=1, le=60)
    sqlite_check_same_thread: bool = Field(default=False)

    # Migration settings
    auto_migrate: bool = Field(default=True)
    migration_timeout: int = Field(default=300, ge=30, le=1800)

    @classmethod
    def from_environment(cls) -> "DatabaseSettings":
        """Create database settings from environment variables."""
        env = get_environment()

        if env == Environment.PRODUCTION:
            # Production requires explicit database URL
            db_url = get_env_var("DATABASE_URL", required=True)
            return cls(
                url=db_url,
                pool_size=int(get_env_var("DB_POOL_SIZE", "20")),
                max_overflow=int(get_env_var("DB_MAX_OVERFLOW", "40")),
                pool_timeout=int(get_env_var("DB_POOL_TIMEOUT", "30")),
                pool_recycle=int(get_env_var("DB_POOL_RECYCLE", "3600")),
                auto_migrate=get_env_var("DB_AUTO_MIGRATE", "false").lower() == "true",
            )

        elif env == Environment.STAGING:
            # Staging can use PostgreSQL or SQLite
            db_url = get_env_var(
                "DATABASE_URL", "postgresql://mcp_user:mcp_pass@localhost/mcp_staging"
            )
            return cls(
                url=db_url,
                pool_size=int(get_env_var("DB_POOL_SIZE", "10")),
                auto_migrate=True,
            )

        elif env == Environment.TESTING:
            # Testing uses in-memory SQLite
            return cls(
                url="sqlite:///:memory:",
                auto_migrate=True,
                sqlite_check_same_thread=False,
            )

        else:  # Development
            # Development uses local SQLite file
            return cls(
                url=get_env_var("DATABASE_URL", "sqlite:///./dev_code_index.db"),
                auto_migrate=True,
            )

    @validator("url")
    def validate_database_url(cls, v):
        """Validate database URL format."""
        try:
            parsed = urlparse(v)
            if not parsed.scheme:
                raise ValueError(
                    "Database URL must include scheme (sqlite://, postgresql://, etc.)"
                )
            return v
        except Exception as e:
            raise ValueError(f"Invalid database URL: {e}")


class SecuritySettings(BaseModel):
    """Security configuration settings."""

    # JWT Configuration
    jwt_secret_key: str = Field(min_length=32, description="JWT signing secret key")
    jwt_algorithm: str = Field(default="HS256", description="JWT signing algorithm")
    access_token_expire_minutes: int = Field(default=30, ge=1, le=1440)
    refresh_token_expire_days: int = Field(default=7, ge=1, le=90)

    # Password Policy
    password_min_length: int = Field(default=8, ge=6, le=128)
    password_require_uppercase: bool = Field(default=True)
    password_require_lowercase: bool = Field(default=True)
    password_require_numbers: bool = Field(default=True)
    password_require_special: bool = Field(default=True)

    # Rate Limiting
    rate_limit_enabled: bool = Field(default=True)
    rate_limit_requests: int = Field(default=100, ge=1, le=10000)
    rate_limit_window: int = Field(default=3600, ge=60, le=86400)

    # CORS Settings
    cors_enabled: bool = Field(default=True)
    cors_allowed_origins: List[str] = Field(default_factory=lambda: ["*"])
    cors_allowed_methods: List[str] = Field(
        default_factory=lambda: ["GET", "POST", "PUT", "DELETE"]
    )
    cors_allowed_headers: List[str] = Field(default_factory=lambda: ["*"])

    # Security Headers
    security_headers_enabled: bool = Field(default=True)
    hsts_max_age: int = Field(default=31536000, ge=0)

    # Admin User Settings
    default_admin_username: str = Field(default="admin")
    default_admin_email: str = Field(default="admin@localhost")

    @classmethod
    def from_environment(cls) -> "SecuritySettings":
        """Create security settings from environment variables."""
        env = get_environment()

        # Generate secure JWT secret if not provided
        jwt_secret = get_env_var("JWT_SECRET_KEY")
        if not jwt_secret:
            if is_production():
                raise ValueError("JWT_SECRET_KEY must be explicitly set in production environment")
            # Generate a secure secret for non-production
            jwt_secret = secrets.token_urlsafe(32)

        if env == Environment.PRODUCTION:
            return cls(
                jwt_secret_key=jwt_secret,
                access_token_expire_minutes=int(get_env_var("JWT_ACCESS_EXPIRE_MINUTES", "15")),
                refresh_token_expire_days=int(get_env_var("JWT_REFRESH_EXPIRE_DAYS", "7")),
                cors_allowed_origins=get_env_var("CORS_ALLOWED_ORIGINS", "").split(","),
                rate_limit_requests=int(get_env_var("RATE_LIMIT_REQUESTS", "60")),
                rate_limit_window=int(get_env_var("RATE_LIMIT_WINDOW", "3600")),
                default_admin_username=get_env_var("DEFAULT_ADMIN_USERNAME", "admin"),
                default_admin_email=get_env_var("DEFAULT_ADMIN_EMAIL", required=True),
            )

        elif env == Environment.STAGING:
            return cls(
                jwt_secret_key=jwt_secret,
                access_token_expire_minutes=int(get_env_var("JWT_ACCESS_EXPIRE_MINUTES", "30")),
                cors_allowed_origins=get_env_var(
                    "CORS_ALLOWED_ORIGINS", "http://localhost:3000"
                ).split(","),
                rate_limit_requests=int(get_env_var("RATE_LIMIT_REQUESTS", "100")),
            )

        elif env == Environment.TESTING:
            return cls(
                jwt_secret_key="test-secret-key-32-characters-long",
                access_token_expire_minutes=5,
                rate_limit_enabled=False,
                cors_enabled=True,
            )

        else:  # Development
            return cls(
                jwt_secret_key=jwt_secret,
                access_token_expire_minutes=int(get_env_var("JWT_ACCESS_EXPIRE_MINUTES", "60")),
                rate_limit_requests=int(get_env_var("RATE_LIMIT_REQUESTS", "1000")),
                cors_allowed_origins=["*"],
            )


class CacheSettings(BaseModel):
    """Cache configuration settings."""

    # Redis Configuration
    redis_url: Optional[str] = Field(default=None, description="Redis connection URL")
    redis_pool_size: int = Field(default=10, ge=1, le=100)
    redis_timeout: int = Field(default=30, ge=1, le=300)

    # Cache TTL Settings
    default_ttl: int = Field(default=3600, ge=60, le=86400)
    symbol_cache_ttl: int = Field(default=1800, ge=60, le=86400)
    search_cache_ttl: int = Field(default=600, ge=60, le=3600)

    # Memory Cache Settings
    memory_cache_size: int = Field(default=1000, ge=100, le=100000)

    @classmethod
    def from_environment(cls) -> "CacheSettings":
        """Create cache settings from environment variables."""
        env = get_environment()

        if env == Environment.PRODUCTION:
            # Production requires Redis
            redis_url = get_env_var("REDIS_URL", required=True)
            return cls(
                redis_url=redis_url,
                redis_pool_size=int(get_env_var("REDIS_POOL_SIZE", "20")),
                default_ttl=int(get_env_var("CACHE_DEFAULT_TTL", "3600")),
                symbol_cache_ttl=int(get_env_var("CACHE_SYMBOL_TTL", "1800")),
                search_cache_ttl=int(get_env_var("CACHE_SEARCH_TTL", "600")),
            )

        elif env == Environment.STAGING:
            # Staging can use Redis if available
            redis_url = get_env_var("REDIS_URL", "redis://localhost:6379")
            return cls(
                redis_url=redis_url,
                default_ttl=int(get_env_var("CACHE_DEFAULT_TTL", "1800")),
            )

        else:  # Development and Testing
            # Use memory cache for simplicity
            return cls(
                redis_url=get_env_var("REDIS_URL"),  # Optional in dev
                memory_cache_size=int(get_env_var("MEMORY_CACHE_SIZE", "1000")),
            )


class MetricsSettings(BaseModel):
    """Metrics and monitoring configuration."""

    # Prometheus Settings
    prometheus_enabled: bool = Field(default=True)
    prometheus_port: int = Field(default=8001, ge=1024, le=65535)
    prometheus_path: str = Field(default="/metrics")

    # Health Check Settings
    health_check_enabled: bool = Field(default=True)
    health_check_interval: int = Field(default=30, ge=5, le=300)

    # Performance Monitoring
    performance_monitoring_enabled: bool = Field(default=True)
    slow_query_threshold: float = Field(default=1.0, ge=0.1, le=60.0)

    @classmethod
    def from_environment(cls) -> "MetricsSettings":
        """Create metrics settings from environment variables."""
        return cls(
            prometheus_enabled=get_env_var("PROMETHEUS_ENABLED", "true").lower() == "true",
            prometheus_port=int(get_env_var("PROMETHEUS_PORT", "8001")),
            health_check_enabled=get_env_var("HEALTH_CHECK_ENABLED", "true").lower() == "true",
            performance_monitoring_enabled=get_env_var(
                "PERFORMANCE_MONITORING_ENABLED", "true"
            ).lower()
            == "true",
            slow_query_threshold=float(get_env_var("SLOW_QUERY_THRESHOLD", "1.0")),
        )


class LoggingSettings(BaseModel):
    """Logging configuration settings."""

    # Log Level
    level: str = Field(default="INFO", pattern="^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")

    # Log Format
    format: str = Field(default="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    json_format: bool = Field(default=False, description="Use JSON structured logging")

    # Log Output
    log_file: Optional[str] = Field(default=None, description="Log file path")
    log_rotation: bool = Field(default=True)
    log_max_size: str = Field(default="100MB")
    log_backup_count: int = Field(default=5, ge=1, le=20)

    # Request Logging
    request_logging_enabled: bool = Field(default=True)
    log_request_body: bool = Field(default=False)
    log_response_body: bool = Field(default=False)

    @classmethod
    def from_environment(cls) -> "LoggingSettings":
        """Create logging settings from environment variables."""
        env = get_environment()

        if env == Environment.PRODUCTION:
            return cls(
                level=get_env_var("LOG_LEVEL", "INFO"),
                json_format=True,  # Production uses structured logging
                log_file=get_env_var("LOG_FILE", "PathUtils.get_log_path()/app.log"),
                log_request_body=False,  # Don't log bodies in production
                log_response_body=False,
            )

        elif env == Environment.TESTING:
            return cls(
                level=get_env_var("LOG_LEVEL", "WARNING"),
                json_format=False,
                log_file=None,  # No file logging in tests
                request_logging_enabled=False,
            )

        else:  # Development and Staging
            return cls(
                level=get_env_var("LOG_LEVEL", "DEBUG"),
                json_format=get_env_var("LOG_JSON_FORMAT", "false").lower() == "true",
                log_file=get_env_var("LOG_FILE"),
                log_request_body=get_env_var("LOG_REQUEST_BODY", "false").lower() == "true",
            )


class SummarizationSettings(BaseModel):
    """LLM model defaults for chunk summarization fallback chain."""

    # Cerebras OSS fallback — Qwen 3 235B (preview) is the most modern model available on Cerebras
    cerebras_model: str = Field(
        default="qwen-3-235b-a22b-instruct-2507", description="Cerebras model for OSS fallback"
    )

    # Anthropic fallback — claude-haiku-4-5 is the current lightweight model
    anthropic_model: str = Field(
        default="claude-haiku-4-5-20251001", description="Anthropic model for commercial fallback"
    )

    # OpenAI fallback — gpt-5.4-nano is cheapest/fastest for short summaries
    openai_model: str = Field(
        default="gpt-5.4-nano", description="OpenAI model for commercial fallback"
    )

    @classmethod
    def from_environment(cls) -> "SummarizationSettings":
        """Create summarization settings from environment variables."""
        return cls(
            cerebras_model=get_env_var("CEREBRAS_MODEL", "qwen-3-235b-a22b-instruct-2507"),
            anthropic_model=get_env_var("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001"),
            openai_model=get_env_var("OPENAI_CHAT_MODEL", "gpt-5.4-nano"),
        )


class RerankingSettings(BaseModel):
    """Reranking configuration for search result optimization."""

    # Enable/disable reranking
    enabled: bool = Field(default=False, description="Enable search result reranking")

    # Reranker type selection
    reranker_type: str = Field(
        default="hybrid",
        pattern="^(cohere|cross-encoder|tfidf|hybrid|voyage|flashrank|none)$",
        description="Type of reranker to use",
    )

    # Voyage AI settings
    voyage_model: str = Field(
        default="rerank-2",
        description="Voyage AI reranking model (rerank-2 or rerank-2-lite)",
    )

    # Cohere settings
    cohere_api_key: Optional[str] = Field(default=None, description="Cohere API key")
    cohere_model: str = Field(default="rerank-english-v2.0", description="Cohere reranking model")

    # Cross-encoder settings
    cross_encoder_model: str = Field(
        default="cross-encoder/ms-marco-MiniLM-L-6-v2",
        description="Cross-encoder model for local reranking",
    )
    cross_encoder_device: str = Field(default="cpu", pattern="^(cpu|cuda|mps)$")

    # Hybrid reranker settings
    hybrid_primary_type: str = Field(
        default="cohere", description="Primary reranker for hybrid mode"
    )
    hybrid_fallback_type: str = Field(
        default="tfidf", description="Fallback reranker for hybrid mode"
    )
    hybrid_primary_weight: float = Field(default=0.7, ge=0.0, le=1.0)
    hybrid_fallback_weight: float = Field(default=0.3, ge=0.0, le=1.0)

    # General settings
    top_k: Optional[int] = Field(
        default=None, ge=1, le=100, description="Number of top results to rerank"
    )
    cache_ttl: int = Field(default=3600, ge=0, le=86400, description="Cache TTL in seconds")

    # Performance settings
    batch_size: int = Field(default=32, ge=1, le=128, description="Batch size for reranking")
    timeout: float = Field(default=5.0, ge=0.1, le=30.0, description="Reranking timeout in seconds")

    @validator("hybrid_primary_weight", "hybrid_fallback_weight")
    def validate_weights(cls, v, values):
        """Ensure weights sum to 1.0 for hybrid mode."""
        if "hybrid_primary_weight" in values and "hybrid_fallback_weight" in values:
            total = values["hybrid_primary_weight"] + values["hybrid_fallback_weight"]
            if abs(total - 1.0) > 0.001:  # Allow small floating point errors
                raise ValueError(f"Hybrid weights must sum to 1.0, got {total}")
        return v

    @classmethod
    def from_environment(cls, policy: "InferencePolicy | None" = None) -> "RerankingSettings":
        """Create reranking settings from environment variables."""
        if policy is None:
            load_local_env_files()
            policy = resolve_inference_policy()
        return cls(
            enabled=policy.reranking_enabled,
            reranker_type=policy.reranker_type or "hybrid",
            cohere_api_key=get_env_var("COHERE_API_KEY"),
            cohere_model=get_env_var("COHERE_MODEL", "rerank-english-v2.0"),
            cross_encoder_model=get_env_var(
                "CROSS_ENCODER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2"
            ),
            voyage_model=get_env_var("VOYAGE_MODEL", "rerank-2"),
            cross_encoder_device=get_env_var("CROSS_ENCODER_DEVICE", "cpu"),
            hybrid_primary_type=get_env_var("HYBRID_PRIMARY_TYPE", "cohere"),
            hybrid_fallback_type=get_env_var("HYBRID_FALLBACK_TYPE", "tfidf"),
            top_k=int(get_env_var("RERANK_TOP_K", "0")) or None,
            cache_ttl=int(get_env_var("RERANK_CACHE_TTL", "3600")),
        )


class Settings(BaseModel):
    """Main application settings."""

    # Application Info
    app_name: str = Field(default="MCP Server")
    app_version: str = Field(default="1.0.0")
    app_description: str = Field(default="Code Index MCP Server")

    # Server Settings
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8000, ge=1024, le=65535)
    workers: int = Field(default=1, ge=1, le=16)

    # Environment
    environment: Environment = Field(default_factory=get_environment)
    debug: bool = Field(default=False)

    # Component Settings
    database: DatabaseSettings = Field(default_factory=DatabaseSettings.from_environment)
    security: SecuritySettings = Field(default_factory=SecuritySettings.from_environment)
    cache: CacheSettings = Field(default_factory=CacheSettings.from_environment)
    metrics: MetricsSettings = Field(default_factory=MetricsSettings.from_environment)
    logging: LoggingSettings = Field(default_factory=LoggingSettings.from_environment)
    reranking: RerankingSettings = Field(default_factory=RerankingSettings.from_environment)
    summarization: SummarizationSettings = Field(
        default_factory=SummarizationSettings.from_environment
    )

    # Feature Flags
    dynamic_plugin_loading: bool = Field(default=True)
    mcp_auto_detect_languages: bool = Field(default=True)
    mcp_language_detect_max_files: int = Field(default=5000)
    mcp_language_detect_min_files: int = Field(default=2)
    mcp_fast_startup: bool = Field(default=False)
    semantic_search_enabled: bool = Field(default=False)
    strict_index_compatibility: bool = Field(default=True)
    # The SQLite schema startup requires: the one this code writes, unless
    # INDEX_SCHEMA_VERSION names another.
    index_schema_version: str = Field(default_factory=_supported_index_schema)
    # Part of the fingerprint of profiles that name none. Existing vectors were built with
    # "2", so following the SQLite schema here would make all of them unusable.
    semantic_chunk_schema_version: str = Field(default="2")
    artifact_provider: str = Field(default="github_actions")
    artifact_local_cache_dir: str = Field(default=".indexes/artifacts")
    artifact_s3_bucket: Optional[str] = Field(default=None)
    artifact_s3_prefix: str = Field(default="mcp-index")
    artifact_routing_default_repo_visibility: str = Field(default="private")
    artifact_routing_default_artifact_size_bytes: int = Field(default=0)
    artifact_routing_default_profile_type: str = Field(default="standard")
    artifact_routing_large_threshold_bytes: int = Field(default=50 * 1024 * 1024)
    artifact_routing_fallback_order: str = Field(default="local_fs,github_actions")
    artifact_delta_enabled: bool = Field(default=False)

    # Semantic Search Configuration
    voyage_api_key: Optional[str] = Field(default=None)
    openai_api_key: Optional[str] = Field(default=None)
    openai_api_base: str = Field(default=DEFAULT_EMBEDDING_ADDRESS)
    qdrant_host: str = Field(default="localhost")
    qdrant_port: int = Field(default=6333)
    qdrant_grpc_port: int = Field(default=6334)
    semantic_embedding_model: str = Field(default="voyage-code-3")
    semantic_collection_name: str = Field(default="code-embeddings")
    semantic_profiles_json: Optional[str] = Field(default=None)
    semantic_default_profile: str = Field(default=DEFAULT_SEMANTIC_PROFILE)
    semantic_autostart_qdrant: bool = Field(default=True)
    semantic_strict_mode: bool = Field(default=False)
    semantic_preflight_timeout_seconds: int = Field(default=10)
    qdrant_compose_file: str = Field(default="docker-compose.qdrant.yml")

    @classmethod
    def from_environment(cls) -> "Settings":
        """Create settings from environment variables."""
        load_local_env_files()
        policy = resolve_inference_policy()
        env = get_environment()

        # Base settings
        settings = cls(
            app_name=get_env_var("APP_NAME", "MCP Server"),
            app_version=get_env_var("APP_VERSION", "1.0.0"),
            host=get_env_var("HOST", "0.0.0.0"),
            port=int(get_env_var("PORT", "8000")),
            environment=env,
            debug=get_env_var("DEBUG", "false").lower() == "true",
            dynamic_plugin_loading=get_env_var("DYNAMIC_PLUGIN_LOADING", "true").lower() == "true",
            mcp_auto_detect_languages=get_env_var("MCP_AUTO_DETECT_LANGUAGES", "true").lower()
            == "true",
            mcp_language_detect_max_files=int(get_env_var("MCP_LANGUAGE_DETECT_MAX_FILES", "5000")),
            mcp_language_detect_min_files=int(get_env_var("MCP_LANGUAGE_DETECT_MIN_FILES", "2")),
            mcp_fast_startup=get_env_var("MCP_FAST_STARTUP", "false").lower() == "true",
            semantic_search_enabled=policy.semantic_search_enabled,
            reranking=RerankingSettings.from_environment(policy),
            strict_index_compatibility=get_env_var("STRICT_INDEX_COMPATIBILITY", "true").lower()
            == "true",
            index_schema_version=(get_env_var("INDEX_SCHEMA_VERSION") or _supported_index_schema()),
            semantic_chunk_schema_version=get_env_var("INDEX_SCHEMA_VERSION", "2"),
            artifact_provider=get_env_var("ARTIFACT_PROVIDER", "github_actions"),
            artifact_local_cache_dir=get_env_var("ARTIFACT_LOCAL_CACHE_DIR", ".indexes/artifacts"),
            artifact_s3_bucket=get_env_var("ARTIFACT_S3_BUCKET"),
            artifact_s3_prefix=get_env_var("ARTIFACT_S3_PREFIX", "mcp-index"),
            artifact_routing_default_repo_visibility=get_env_var(
                "ARTIFACT_ROUTING_DEFAULT_REPO_VISIBILITY", "private"
            ),
            artifact_routing_default_artifact_size_bytes=int(
                get_env_var("ARTIFACT_ROUTING_DEFAULT_ARTIFACT_SIZE_BYTES", "0")
            ),
            artifact_routing_default_profile_type=get_env_var(
                "ARTIFACT_ROUTING_DEFAULT_PROFILE_TYPE", "standard"
            ),
            artifact_routing_large_threshold_bytes=int(
                get_env_var("ARTIFACT_ROUTING_LARGE_THRESHOLD_BYTES", str(50 * 1024 * 1024))
            ),
            artifact_routing_fallback_order=get_env_var(
                "ARTIFACT_ROUTING_FALLBACK_ORDER", "local_fs,github_actions"
            ),
            artifact_delta_enabled=get_env_var("ARTIFACT_DELTA_ENABLED", "false").lower() == "true",
            voyage_api_key=get_env_var("VOYAGE_API_KEY"),
            openai_api_key=get_env_var("OPENAI_API_KEY"),
            openai_api_base=get_env_var("OPENAI_API_BASE", DEFAULT_EMBEDDING_ADDRESS),
            qdrant_host=get_env_var("QDRANT_HOST", "localhost"),
            qdrant_port=int(get_env_var("QDRANT_PORT", "6333")),
            qdrant_grpc_port=int(get_env_var("QDRANT_GRPC_PORT", "6334")),
            semantic_embedding_model=get_env_var("SEMANTIC_EMBEDDING_MODEL", "voyage-code-3"),
            semantic_collection_name=get_env_var("SEMANTIC_COLLECTION_NAME", "code-embeddings"),
            semantic_profiles_json=get_env_var("SEMANTIC_PROFILES_JSON"),
            semantic_default_profile=(get_env_var("SEMANTIC_DEFAULT_PROFILE") or "").strip()
            or DEFAULT_SEMANTIC_PROFILE,
            semantic_autostart_qdrant=get_env_var("SEMANTIC_AUTOSTART_QDRANT", "true").lower()
            == "true",
            semantic_strict_mode=policy.semantic_strict_mode,
            semantic_preflight_timeout_seconds=int(
                get_env_var("SEMANTIC_PREFLIGHT_TIMEOUT_SECONDS", "10")
            ),
            qdrant_compose_file=get_env_var("QDRANT_COMPOSE_FILE", "docker-compose.qdrant.yml"),
        )

        # Environment-specific overrides
        if env == Environment.PRODUCTION:
            settings.debug = False
            settings.workers = int(get_env_var("WORKERS", "4"))
        elif env == Environment.DEVELOPMENT:
            settings.debug = get_env_var("DEBUG", "true").lower() == "true"
            settings.workers = 1

        return settings

    @model_validator(mode="after")
    def validate_production_settings(self):
        """Validate settings for production environment."""
        if self.environment == Environment.PRODUCTION:
            # Production validation
            if self.debug:
                raise ValueError("Debug mode must be disabled in production")

            if self.security and len(self.security.jwt_secret_key) < 32:
                raise ValueError("JWT secret key must be at least 32 characters in production")

        return self

    def get_database_url(self) -> str:
        """Get the database connection URL."""
        return self.database.url

    def is_redis_enabled(self) -> bool:
        """Check if Redis caching is enabled."""
        return self.cache.redis_url is not None

    def is_prometheus_enabled(self) -> bool:
        """Check if Prometheus metrics are enabled."""
        return self.metrics.prometheus_enabled

    def _load_profiles_yaml(self) -> Dict[str, Any]:
        """Load semantic profile YAML payload when available."""
        yaml_path = _find_profiles_yaml()
        if not yaml_path:
            return {}
        with open(yaml_path, "r", encoding="utf-8") as handle:
            return _read_profiles(handle) or {}

    def get_semantic_profiles_config(
        self, *, for_identity: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        """Get configured semantic profile definitions.

        If no explicit profile JSON is configured, returns a legacy-default profile
        derived from existing semantic settings for backward compatibility.

        *for_identity* gives the values that identify existing vectors. They stay as they
        always were, so that an upgrade keeps every vector, and may differ from the
        addresses and keys in use. Never send anything by them.
        """
        if self.semantic_profiles_json:
            try:
                parsed = json.loads(self.semantic_profiles_json)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid SEMANTIC_PROFILES_JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("SEMANTIC_PROFILES_JSON must decode to an object")
            return parsed

        chunker_version = self._detect_treesitter_chunker_version()
        payload = self._load_profiles_yaml()
        profile_map = payload.get("profiles") or {}
        if isinstance(profile_map, dict) and profile_map:
            converted: Dict[str, Dict[str, Any]] = {}
            for profile_id, config in profile_map.items():
                model = config.get("model") or {}
                auth = config.get("auth") or {}
                serving = config.get("serving") or {}
                vllm = serving.get("vllm") or {}
                vector_store = config.get("vector_store") or {}
                metadata = config.get("metadata") or {}
                normalization = config.get("normalization") or {}
                summarization = config.get("summarization")
                if not isinstance(summarization, Mapping):
                    summarization = {}

                provider = str(config.get("provider", "voyage"))
                embedding_base = _resolve_semantic_base_url(
                    vllm,
                    primary_env="SEMANTIC_EMBEDDING_BASE_URL",
                    legacy_env="VLLM_EMBEDDING_BASE_URL",
                    fallback=(
                        self.openai_api_base
                        if for_identity or (self.openai_api_base or "").strip()
                        else DEFAULT_EMBEDDING_ADDRESS
                    ),
                    for_identity=for_identity,
                )
                embedding_api_key_env = str(auth.get("api_key_env") or "OPENAI_API_KEY")
                enrichment_base = _resolve_semantic_base_url(
                    summarization,
                    primary_env="SEMANTIC_ENRICHMENT_BASE_URL",
                    legacy_env="VLLM_SUMMARIZATION_BASE_URL",
                    fallback=DEFAULT_SUMMARY_ADDRESS,
                    for_identity=for_identity,
                )
                # The name the summary writer reads, never the embedding key of another
                # endpoint. Only the identity still has that one.
                enrichment_api_key_env = str(
                    summarization.get("api_key_env")
                    or (embedding_api_key_env if for_identity else "OPENAI_API_KEY")
                )
                enrichment_model = _expand_env_vars(
                    str(
                        summarization.get("model_name")
                        or os.environ.get("SEMANTIC_ENRICHMENT_MODEL", "chat")
                    )
                )
                embedding_model = str(model.get("name") or self.semantic_embedding_model)

                converted[profile_id] = {
                    "provider": provider,
                    "model_name": embedding_model,
                    "model_version": str(
                        model.get("version") or metadata.get("embed_schema_version") or "1"
                    ),
                    "vector_dimension": int(
                        model.get("output_dimension") or vector_store.get("vector_size") or 1024
                    ),
                    "distance_metric": str(vector_store.get("distance") or "cosine"),
                    "normalization_policy": (
                        "l2" if normalization.get("l2_normalize_vectors") else "provider-default"
                    ),
                    "chunk_schema_version": str(
                        metadata.get("chunk_schema_version") or self.semantic_chunk_schema_version
                    ),
                    "chunker_version": chunker_version,
                    "build_metadata": {
                        "openai_api_base": embedding_base,
                        "openai_api_key_env": embedding_api_key_env,
                        "embedding_api_base": embedding_base,
                        "embedding_model_name": embedding_model,
                        "embedding_api_key_env": embedding_api_key_env,
                        "enrichment_api_base": enrichment_base,
                        "enrichment_model_name": enrichment_model,
                        "enrichment_api_key_env": enrichment_api_key_env,
                        "collection_name": str(
                            vector_store.get("collection") or self.semantic_collection_name
                        ),
                    },
                }
                if for_identity:
                    continue
                if not _switched_on(config.get("enabled")):
                    converted[profile_id]["enabled"] = False
                if unusable := _missing_provider(profile_id, config):
                    converted[profile_id]["unusable"] = unusable

            return converted

        return {
            "legacy-default": {
                "provider": "voyage",
                "model_name": self.semantic_embedding_model,
                "model_version": "legacy",
                "vector_dimension": 1024,
                "distance_metric": "cosine",
                "normalization_policy": "provider-default",
                "chunk_schema_version": self.semantic_chunk_schema_version,
                "chunker_version": chunker_version,
            }
        }

    def get_semantic_default_profile(self) -> str:
        """Resolve semantic default profile with safe fallback behavior."""
        configured = (self.semantic_default_profile or "").strip() or DEFAULT_SEMANTIC_PROFILE
        profiles = self.get_semantic_profiles_config()
        if configured and configured in profiles:
            return configured
        if (
            configured == "oss_high"
            and not self.semantic_profiles_json
            and set(profiles) == {"legacy-default"}
        ):
            return "legacy-default"
        if configured and configured != "legacy-default" and configured not in profiles:
            raise ValueError(
                f"Configured SEMANTIC_DEFAULT_PROFILE '{configured}' not found in profile set"
            )
        return next(iter(profiles.keys()))

    def get_profile_summarization_config(self, profile_id: str) -> Dict[str, Any]:
        """Return summarization config for a profile merged with settings-level fallback models.

        Always returns a dict. The ``base_url`` key is only present when the profile
        defines a primary summarization endpoint. Fallback model names are always
        included so ``ChunkWriter`` can use them without reading env vars directly.
        ``enabled`` is only present when the profile sets ``summarization.enabled``, gives
        ``summarization`` a plain value such as ``false``, is itself switched off, is not
        defined or names an address that cannot be used.
        """
        profile_cfg: Dict[str, Any] = {}
        # Without the address that the profile means, code would go to a hosted provider.
        refused: Optional[str] = None
        if self.semantic_profiles_json:
            profile_map = self.get_semantic_profiles_config()
            profile = profile_map.get(profile_id) or {}
            section = profile.get("summarization")
            metadata = profile.get("build_metadata") or {}
            address = str(metadata.get("enrichment_api_base") or "").strip()
            other = section.get("base_url") if isinstance(section, Mapping) else None
            if other and other != metadata.get("enrichment_api_base"):
                refused = (
                    f"Semantic profile {profile_id!r} names a summary address in "
                    "summarization.base_url. In SEMANTIC_PROFILES_JSON, only "
                    "build_metadata.enrichment_api_base is used, so no code goes to a summary "
                    "model. Move the address there, and the key name in "
                    "summarization.api_key_env to build_metadata.enrichment_api_key_env."
                )
            elif not address and (
                "enrichment_api_base" in metadata
                or (isinstance(section, Mapping) and "base_url" in section)
            ):
                refused = _blank_summary_address(profile_id, "build_metadata.enrichment_api_base")
            if address:
                profile_cfg = {
                    "base_url": metadata["enrichment_api_base"],
                    "model_name": metadata.get("enrichment_model_name") or "chat",
                    "api_key_env": metadata.get("enrichment_api_key_env") or "OPENAI_API_KEY",
                }
        else:
            payload = self._load_profiles_yaml()
            profile_map = payload.get("profiles") or {}
            profile = profile_map.get(profile_id) or {}
            section = profile.get("summarization")
            profile_cfg = dict(section) if isinstance(section, Mapping) else {}
        if profile_cfg and not self.semantic_profiles_json:
            profile_cfg["base_url"] = _resolve_semantic_base_url(
                profile_cfg,
                primary_env="SEMANTIC_ENRICHMENT_BASE_URL",
                legacy_env="VLLM_SUMMARIZATION_BASE_URL",
                fallback=DEFAULT_SUMMARY_ADDRESS,
            )
            if not profile_cfg["base_url"]:
                refused = _blank_summary_address(
                    profile_id, "summarization.base_url or SEMANTIC_ENRICHMENT_BASE_URL"
                )
            if profile_cfg.get("model_name"):
                profile_cfg["model_name"] = _expand_env_vars(str(profile_cfg["model_name"]))
            else:  # Blank means not named.
                profile_cfg.pop("model_name", None)
        switch = section.get("enabled") if isinstance(section, Mapping) else section
        if switch is not None:
            profile_cfg["enabled"] = _switched_on(switch)
        profile_off = profile_off_reason(profile_id, profile)
        if not profile_off and not self.semantic_profiles_json and profile:
            profile_off = _missing_provider(profile_id, profile)
        if not profile_off and _switched_on(profile_cfg.get("enabled")):
            profile_off = refused
        if profile_map and not profile_map.get(profile_id):
            profile_off = (
                f"Semantic profile {profile_id!r} is not defined or empty, so no code goes to a "
                "model. "
                "Name a defined profile in SEMANTIC_DEFAULT_PROFILE."
            )
        if profile_off:
            profile_cfg.update(enabled=False, profile_off=profile_off)

        return {
            **profile_cfg,
            # Settings-controlled fallback models (env vars override defaults)
            "cerebras_model": self.summarization.cerebras_model,
            "anthropic_model": self.summarization.anthropic_model,
            "openai_model": self.summarization.openai_model,
        }

    def _detect_treesitter_chunker_version(self) -> str:
        """Return installed treesitter-chunker version label for metadata."""
        try:
            return f"treesitter-chunker@{version('treesitter-chunker')}"
        except PackageNotFoundError:
            return "treesitter-chunker@not-installed"


# ---------------------------------------------------------------------------
# Deployment profiles (IF-0-INFERPROFILES-1)
# ---------------------------------------------------------------------------
#
# A profile is an explicit, declarative statement of an inference posture: which
# embedding provider is used, which reranker path is taken, whether commercial
# source-code egress is involved (with a human-readable disclosure), and whether
# the profile depends on learned models at all.
#
# This registry is intentionally PURE DATA (identifier strings + enums). It does
# NOT import ``embedding_providers`` or ``reranker`` at module scope: those pull
# heavy optional dependencies (voyageai, torch) and settings.py is imported
# broadly. Live construction of a provider/reranker is a caller concern; the
# registry only declares the wiring so that resolution stays network-free and
# side-effect-free. In particular, resolving/degrading a profile NEVER touches a
# Qdrant collection — collection lifecycle stays fail-closed in INFERSAFE's
# ``ensure_qdrant_collection`` (default ``allow_recreate=False``), and this
# module never calls it.


class DeploymentProfile(str, Enum):
    """The four supported inference deployment postures."""

    #: Optional local/in-process inference. In-process rerank (FlashRank /
    #: cross-encoder) via the RERANKEND standalone-profile gate; optional local
    #: embedding if configured. No commercial egress. Learned models opt-in.
    STANDALONE_LOCAL = "standalone_local"

    #: Endpoint inference against a private OpenAI-compatible / ai-stack endpoint
    #: (OpenAI-compatible embeddings + ``EndpointReranker``) plus Qdrant. No
    #: commercial egress.
    FLEET_LOCAL = "fleet_local"

    #: Commercial endpoint providers (Voyage embeddings / Cohere reranking).
    #: MUST be opt-in and is visibly marked as source-code egress.
    COMMERCIAL = "commercial"

    #: No learned-model dependency at all: BM25 / symbol search only. This is the
    #: dependency-free path and the safe degradation target.
    LEXICAL_ONLY = LEXICAL_ONLY_PROFILE


class RerankerPath(str, Enum):
    """Which reranker construction path a profile declares."""

    #: No reranking (lexical/symbol ordering only).
    NONE = "none"

    #: In-process reranker behind ``RerankerFactory.create_standalone_reranker``
    #: (requires ``standalone_profile=True``).
    STANDALONE_IN_PROCESS = "standalone_in_process"

    #: ``EndpointReranker`` over the ``rerank.v1`` wire contract (private stack).
    ENDPOINT = "endpoint"

    #: Commercial endpoint reranker (Cohere ``/v2/rerank`` adapter). Egress.
    COMMERCIAL_ENDPOINT = "commercial_endpoint"


#: Safe default posture. Deliberately the dependency-free, no-egress profile so
#: that neither commercial egress nor learned-model dependency is ever selected
#: implicitly (INFERGATE owns any default-enablement decision).
DEFAULT_DEPLOYMENT_PROFILE = DeploymentProfile.LEXICAL_ONLY

_NO_EGRESS_DISCLOSURE = (
    "No source-code egress: inference stays on operator-controlled infrastructure."
)


class CommercialEgressNotOptedIn(ValueError):
    """Raised when a commercial (source-code egress) profile is selected without
    an explicit opt-in. Commercial egress is never implicit."""


@dataclass(frozen=True)
class DeploymentProfileContract:
    """Declarative contract for one deployment profile.

    Attributes:
        profile: The :class:`DeploymentProfile` this contract describes.
        embedding_provider: Embedding provider *name string* (as understood by
            ``create_embedding_provider``), or ``None`` when the profile uses no
            embedding provider (``lexical_only``).
        embedding_provider_locality: Human label for where embeddings run
            (``"local"``, ``"private_endpoint"``, ``"commercial"``, ``"none"``).
        reranker_path: Which :class:`RerankerPath` the profile declares.
        requires_learned_models: Whether the profile depends on any learned model
            (embedding or reranker). ``lexical_only`` is the only ``False``.
        commercial_egress: Whether resolving this profile sends source code to a
            third-party commercial API.
        egress_disclosure: Human-readable disclosure string (always present).
        fallback_profile: Profile to degrade to on provider unavailability, or
            ``None`` if the profile is already the terminal fallback. Fallbacks
            never escalate into commercial egress.
        description: Operator-facing one-line description.
    """

    profile: DeploymentProfile
    embedding_provider: Optional[str]
    embedding_provider_locality: str
    reranker_path: RerankerPath
    requires_learned_models: bool
    commercial_egress: bool
    egress_disclosure: str
    fallback_profile: Optional[DeploymentProfile]
    description: str

    @property
    def is_lexical_only(self) -> bool:
        return self.profile is DeploymentProfile.LEXICAL_ONLY


#: The frozen profile registry. Keep this declarative; add construction logic in
#: callers, not here.
DEPLOYMENT_PROFILES: Dict[DeploymentProfile, DeploymentProfileContract] = {
    DeploymentProfile.STANDALONE_LOCAL: DeploymentProfileContract(
        profile=DeploymentProfile.STANDALONE_LOCAL,
        embedding_provider="openai_compatible",
        embedding_provider_locality="local",
        reranker_path=RerankerPath.STANDALONE_IN_PROCESS,
        requires_learned_models=True,
        commercial_egress=False,
        egress_disclosure=_NO_EGRESS_DISCLOSURE,
        fallback_profile=DeploymentProfile.LEXICAL_ONLY,
        description=(
            "Optional local/in-process inference (in-process FlashRank / "
            "cross-encoder rerank via the standalone profile flag; local "
            "embedding if configured). Learned models are opt-in."
        ),
    ),
    DeploymentProfile.FLEET_LOCAL: DeploymentProfileContract(
        profile=DeploymentProfile.FLEET_LOCAL,
        embedding_provider="openai_compatible",
        embedding_provider_locality="private_endpoint",
        reranker_path=RerankerPath.ENDPOINT,
        requires_learned_models=True,
        commercial_egress=False,
        egress_disclosure=_NO_EGRESS_DISCLOSURE,
        fallback_profile=DeploymentProfile.LEXICAL_ONLY,
        description=(
            "Endpoint inference via a private OpenAI-compatible / ai-stack "
            "endpoint (OpenAI-compatible embeddings + EndpointReranker) plus "
            "Qdrant. No commercial egress."
        ),
    ),
    DeploymentProfile.COMMERCIAL: DeploymentProfileContract(
        profile=DeploymentProfile.COMMERCIAL,
        embedding_provider="voyage",
        embedding_provider_locality="commercial",
        reranker_path=RerankerPath.COMMERCIAL_ENDPOINT,
        requires_learned_models=True,
        commercial_egress=True,
        egress_disclosure=(
            "SOURCE-CODE EGRESS: source code is sent to third-party commercial "
            "APIs (Voyage AI embeddings and/or Cohere reranking). This profile "
            "must be explicitly opted into and is never selected implicitly."
        ),
        fallback_profile=DeploymentProfile.LEXICAL_ONLY,
        description=(
            "Commercial endpoint providers (Voyage / Cohere). Opt-in only and "
            "visibly marked as source-code egress."
        ),
    ),
    DeploymentProfile.LEXICAL_ONLY: DeploymentProfileContract(
        profile=DeploymentProfile.LEXICAL_ONLY,
        embedding_provider=None,
        embedding_provider_locality="none",
        reranker_path=RerankerPath.NONE,
        requires_learned_models=False,
        commercial_egress=False,
        egress_disclosure=_NO_EGRESS_DISCLOSURE,
        fallback_profile=None,
        description=(
            "No learned-model dependency at all (BM25 / symbol search only). "
            "Dependency-free path and the safe degradation target."
        ),
    ),
}


def _coerce_profile(profile: "DeploymentProfile | str") -> DeploymentProfile:
    """Coerce a string or enum into a :class:`DeploymentProfile`."""
    if isinstance(profile, DeploymentProfile):
        return profile
    try:
        return DeploymentProfile(str(profile).strip().lower())
    except ValueError as exc:
        valid = ", ".join(p.value for p in DeploymentProfile)
        raise ValueError(
            f"Unknown deployment profile {profile!r}. Valid profiles: {valid}."
        ) from exc


def resolve_deployment_profile(
    profile: "DeploymentProfile | str" = DEFAULT_DEPLOYMENT_PROFILE,
    *,
    allow_commercial: bool = False,
) -> DeploymentProfileContract:
    """Resolve a deployment profile name/enum into its declarative contract.

    Commercial egress is never implicit: selecting the ``commercial`` profile
    requires ``allow_commercial=True`` (the operator's explicit opt-in). Any
    other profile resolves without egress.

    Args:
        profile: Profile name string or :class:`DeploymentProfile`. Defaults to
            the safe, dependency-free :data:`DEFAULT_DEPLOYMENT_PROFILE`.
        allow_commercial: Must be ``True`` to resolve the ``commercial`` profile.

    Returns:
        The frozen :class:`DeploymentProfileContract` for the profile.

    Raises:
        ValueError: on an unknown profile name.
        CommercialEgressNotOptedIn: when a commercial-egress profile is selected
            without ``allow_commercial=True``.
    """
    resolved = _coerce_profile(profile)
    contract = DEPLOYMENT_PROFILES[resolved]
    if contract.commercial_egress and not allow_commercial:
        raise CommercialEgressNotOptedIn(
            f"Profile '{resolved.value}' involves source-code egress and must be "
            "opted into explicitly (allow_commercial=True). "
            f"{contract.egress_disclosure}"
        )
    return contract


#: Env var that operators must set truthy (e.g. ``1``) to opt into commercial
#: source-code egress. Absent/falsey -> commercial resolution is refused.
ALLOW_COMMERCIAL_EGRESS_ENV = "MCP_ALLOW_COMMERCIAL_EGRESS"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _env_truthy(value: Optional[str]) -> bool:
    """Return ``True`` when *value* is an explicit truthy opt-in token."""
    return value is not None and value.strip().lower() in _TRUTHY


def resolve_active_deployment_profile(
    env: Optional[Mapping[str, str]] = None,
) -> DeploymentProfileContract:
    """Resolve the *active* deployment profile from the environment.

    This is the stable entry point that the semantic-indexer and dispatcher
    lanes call to gate live provider/reranker construction. It reads the active
    profile name from :data:`ACTIVE_PROFILE_ENV` (``MCP_DEPLOYMENT_PROFILE``),
    defaulting to the safe, dependency-free :data:`DEFAULT_DEPLOYMENT_PROFILE`
    (``lexical_only``) when unset.

    Commercial egress is never implicit: selecting the ``commercial`` profile
    requires the operator to have explicitly opted in via
    :data:`ALLOW_COMMERCIAL_EGRESS_ENV` (``MCP_ALLOW_COMMERCIAL_EGRESS=1``).
    Without that opt-in, resolving ``commercial`` raises
    :class:`CommercialEgressNotOptedIn`.

    Args:
        env: Optional environment mapping to read from (defaults to
            ``os.environ``). Injectable so callers/tests need not mutate the
            process environment.

    Returns:
        The frozen :class:`DeploymentProfileContract` for the active profile.

    Raises:
        ValueError: when ``MCP_DEPLOYMENT_PROFILE`` names an unknown profile.
        CommercialEgressNotOptedIn: when ``commercial`` is selected without the
            explicit ``MCP_ALLOW_COMMERCIAL_EGRESS`` opt-in.
    """
    environ = os.environ if env is None else env
    profile_name = deployment_profile_name(environ)
    if profile_name is None:
        profile_name = DEFAULT_DEPLOYMENT_PROFILE.value
    allow_commercial = _env_truthy(environ.get(ALLOW_COMMERCIAL_EGRESS_ENV))
    return resolve_deployment_profile(profile_name, allow_commercial=allow_commercial)


def deployment_profile_is_explicitly_set(
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return ``True`` only when the operator explicitly selected a profile.

    This is the LEGACY discriminator: :func:`resolve_active_deployment_profile`
    defaults an unset environment to ``lexical_only`` (the safe *contract*
    default), but enforcement lanes must distinguish "operator never opted into
    the profile system" (env var absent) from "operator explicitly chose
    lexical_only". Only the former preserves pre-existing, unrestricted behavior.
    """
    return deployment_profile_name(env) is not None


def commercial_egress_allowed(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return ``True`` when constructing a commercial (egress) provider is allowed.

    Backward-compatible policy:

    * Profile **unset** (env var absent) -> ``True`` (LEGACY: the operator never
      opted into the profile system, so preserve pre-existing behavior where a
      configured commercial provider builds without restriction).
    * Profile **explicitly** set to ``commercial`` **with**
      ``MCP_ALLOW_COMMERCIAL_EGRESS=1`` -> ``True`` (explicit opt-in).
    * Profile explicitly set to any other value, or ``commercial`` without the
      opt-in flag -> ``False``.

    Never raises: an unknown explicit profile name is treated as not permitting
    commercial egress (fail-closed). Use :func:`resolve_active_deployment_profile`
    when a raising contract check is desired.
    """
    profile_name = deployment_profile_name(env)
    if profile_name is None:
        return True  # LEGACY: unset -> allow (pre-existing behavior).
    environ = os.environ if env is None else env
    try:
        profile = _coerce_profile(profile_name)
    except ValueError:
        return False  # Unknown explicit profile: fail closed.
    contract = DEPLOYMENT_PROFILES[profile]
    if not contract.commercial_egress:
        return False
    return _env_truthy(environ.get(ALLOW_COMMERCIAL_EGRESS_ENV))


#: Domains of hosted model APIs. A profile that names one, or a subdomain, is
#: commercial whatever its ID or provider label says.
_COMMERCIAL_MODEL_DOMAINS = (
    "ai21.com",
    "ai-gateway.vercel.sh",
    "anthropic.com",
    "api.cloudflare.com",
    "api.nvidia.com",
    "baseten.co",
    "bigmodel.cn",
    "cerebras.ai",
    "cognitiveservices.azure.com",
    "cohere.ai",
    "cohere.com",
    "dashscope.aliyuncs.com",
    "dashscope-intl.aliyuncs.com",
    "deepinfra.com",
    "deepseek.com",
    "fireworks.ai",
    "gateway.ai.cloudflare.com",
    "githubcopilot.com",
    "googleapis.com",
    "groq.com",
    "huggingface.co",
    "hyperbolic.xyz",
    "inference.ai.azure.com",
    "minimax.io",
    "mistral.ai",
    "models.ai.azure.com",
    "models.github.ai",
    "moonshot.ai",
    "moonshot.cn",
    "novita.ai",
    "openai.azure.com",
    "openai.com",
    "openrouter.ai",
    "perplexity.ai",
    "replicate.com",
    "sambanova.ai",
    "services.ai.azure.com",
    "siliconflow.cn",
    "siliconflow.com",
    "together.ai",
    "together.xyz",
    "voyageai.com",
    "x.ai",
    "z.ai",
)


#: Stands for an address that cannot be shown safely.
HIDDEN_ADDRESS = "the configured address"


def shown_address(url: str) -> str:
    """Return *url* as messages and reports may show it: no credentials, query or fragment.

    An unescaped "/", "?" or "#" in a password moves its rest, and the "@", out of the host
    part. The parts of such an address are not what they seem, so none of it is shown.
    """
    try:
        parts = urlsplit(url.strip())
        _ = parts.port  # Raises for a bad one, which can be a piece of a password.
    except ValueError:
        return HIDDEN_ADDRESS
    if "@" in parts.path + parts.query + parts.fragment:
        return HIDDEN_ADDRESS
    host = parts.netloc.rpartition("@")[2]
    return parts._replace(netloc=host, query="", fragment="").geturl()


def is_server_address(location: str) -> bool:
    """Return whether *location* is an http(s) address and not a folder."""
    return location.strip().lower().startswith(("http://", "https://"))


def shown_host(url: str) -> str:
    """Return the host of *url* for a message, under the rules of :func:`shown_address`."""
    return urlsplit(shown_address(url)).hostname or "the configured host"


def is_known_hosted_endpoint(url: str) -> bool:
    """Return whether the address is readable and on the list of hosted model APIs."""
    try:
        host = (urlparse(url.strip()).hostname or "").rstrip(".")
    except ValueError:
        return False
    return (
        any(host == domain or host.endswith(f".{domain}") for domain in _COMMERCIAL_MODEL_DOMAINS)
        # Other amazonaws.com names can be the operator's own servers.
        or (host.startswith("bedrock") and host.endswith(".amazonaws.com"))
    )


def _is_commercial_endpoint(url: str) -> bool:
    """Recognize hosted model APIs. An unreadable destination is never assumed private.

    Nor is a non-ASCII host: an HTTP client may rewrite it, such as ``api。openai。com``
    to ``api.openai.com``.
    """
    try:
        host = (urlparse(url.strip()).hostname or "").rstrip(".")
    except ValueError:
        return True
    return not host or not host.isascii() or is_known_hosted_endpoint(url)


def endpoint_egress_allowed(url: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Return whether a configured model endpoint may receive source code.

    Permitted commercial egress, including the unset legacy posture, allows any
    endpoint. Otherwise only known hosted APIs are refused, so an operator's own
    host keeps working under any name. A private proxy to a hosted API cannot be
    recognized here. Check :func:`learned_models_allowed` separately.
    """
    return commercial_egress_allowed(env) or not _is_commercial_endpoint(url)


#: Example keys that are not recognizable by shape. This repository ships or documents each,
#: except ``empty``, which is vLLM's own.
_PLACEHOLDER_API_KEYS = frozenset({"dummy-local-key", "empty", "key", "local", "vllm-local"})

#: Shapes of an unedited example: ``your-key``, ``<key>``, ``replace-with-...``, a secret
#: reference or variable nobody resolved, and ``sk-xxxx`` or ``...``. No provider issues
#: keys like these. Anything else is treated as real.
_PLACEHOLDER_API_KEY_SHAPE = re.compile(
    r"your[-_ ].*|<.*>|replace[-_]with[-_].*|op://.*|\$\w+|\$\{.*\}"
    r"|(?:[a-z]+-)*(?:x{3,}|\.{3,}|\*{3,})"
)

#: Suffixes assumed private. Most are reserved for local use. ``.svc`` is Kubernetes, and
#: ``.ts.net`` is Tailscale, whose Funnel can publish such a name, even someone else's.
_PRIVATE_HOST_SUFFIXES = (
    ".home.arpa",
    ".internal",
    ".lan",
    ".local",
    ".localhost",
    ".svc",
    ".ts.net",
)


class ModelEndpointRefused(RuntimeError):
    """Source text may not be sent to an endpoint. The message is safe to log.

    It names the setting to change first, because callers may cut long text, and it never
    holds a key.
    """


def own_refusal(exc: BaseException) -> Optional[RuntimeError]:
    """Return a copy of *exc*, or of the error it was raised from, if it is a refusal of ours.

    Only these types are safe to show: this project writes their whole text, and it names
    the setting to change. Any other error can quote the query, source text, credentials
    or a server's answer, so it gives ``None``. The copy has no frames and no chained error.
    """
    for error in (exc, exc.__cause__):
        if isinstance(error, (ModelEndpointRefused, QdrantAuthConfigError)):
            return type(error)(str(error))
    return None


def refusal_reason(exc: BaseException) -> Optional[str]:
    """Return the text of :func:`own_refusal`, or ``None``."""
    refusal = own_refusal(exc)
    return str(refusal) if refusal else None


def loggable_failure(exc: BaseException) -> str:
    """Name a failure. Only a refusal keeps its text: it names the setting that fixes it."""
    return refusal_reason(exc) or type(exc).__name__


def profile_endpoint_setting(variable: str, json_name: str) -> str:
    """Name the setting that decides a semantic profile's address, for a refusal.

    *variable* has no effect on profiles from ``SEMANTIC_PROFILES_JSON``. *json_name* is
    what sets the address there.
    """
    if get_env_var("SEMANTIC_PROFILES_JSON"):
        return f"{json_name} in SEMANTIC_PROFILES_JSON"
    return variable


def hosted_api_key(key: Optional[str]) -> Optional[str]:
    """Return *key* if a hosted API could accept it: a blank or placeholder key is missing."""
    text = (key or "").strip().lower()
    if not text or text in _PLACEHOLDER_API_KEYS or _PLACEHOLDER_API_KEY_SHAPE.fullmatch(text):
        return None
    return key


def endpoint_is_self_hosted(url: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Return whether an endpoint is assumed to be the operator's own, so it may need no key.

    That means a loopback, private or Tailscale address, a private suffix, a name without a
    dot, or any endpoint not known to be commercial under an explicit ``standalone_local``
    or ``fleet_local`` deployment profile. A name such as ``ai`` is assumed to resolve on
    the operator's network, although ``.ai`` is also a public top-level domain.
    """
    if _is_commercial_endpoint(url):
        return False
    profile = (deployment_profile_name(env) or "").strip().lower()
    if profile in (DeploymentProfile.STANDALONE_LOCAL.value, DeploymentProfile.FLEET_LOCAL.value):
        return True
    host = (urlparse(url.strip()).hostname or "").rstrip(".")
    try:
        # inet_aton also reads the short forms, such as 134744072 for 8.8.8.8.
        address = ipaddress.ip_address(host if ":" in host else socket.inet_aton(host))
    except OSError, ValueError:
        return "." not in host or host.endswith(_PRIVATE_HOST_SUFFIXES)
    # Tailscale uses the shared range, which is_private leaves out.
    return address.is_private or address in ipaddress.ip_network("100.64.0.0/10")


def is_key_variable(name: str) -> bool:
    """Return whether *name* can be shown as the name of a key's variable.

    A key pasted where its variable's name belongs is no variable that is set, and does not
    look like ``OPENAI_API_KEY``.
    """
    words = r"(KEY|TOKEN|SECRET|PASS|PASSWORD|AUTH|CREDENTIALS?)"
    return name in os.environ or bool(
        re.fullmatch(rf"(?=.*{words}(_|$))[A-Z][A-Z0-9]*(_[A-Z0-9]+)*", name)
    )


def endpoint_api_key(url: str, key: Optional[str], setting: str) -> str:
    """Return the key to send source text to *url* with. *setting* is its variable.

    A self-hosted endpoint needs no key and gets a placeholder. Anywhere else a missing,
    blank or placeholder key raises :class:`ModelEndpointRefused`.
    """
    if endpoint_is_self_hosted(url):
        return key if key and key.strip() else "vllm-local"
    if usable := hosted_api_key(key):
        return usable
    if _is_commercial_endpoint(url):
        remedy = "a real key"
        reason = "the endpoint is a hosted API or has an unreadable address"
    else:
        remedy = "its key, or to any value that is not a placeholder if the server checks none"
        reason = f"{shown_host(url)} is not known to be private"
    if not is_key_variable(setting):
        setting = "the profile's api_key_env to the name of a key variable, and that variable"
    raise ModelEndpointRefused(
        f"Set {setting} to {remedy}. It is missing, blank or a placeholder, and {reason}, "
        "so nothing was sent to it."
    )


def permitted_api_key(url: str, key: Optional[str], setting: str, url_setting: str) -> str:
    """Apply the deployment profile's destination rule, then :func:`endpoint_api_key`.

    *url_setting* is the variable that sets the address. A key would not help an address
    the profile forbids, so that refusal comes first.
    """
    if not endpoint_egress_allowed(url):
        raise ModelEndpointRefused(
            f"Set {url_setting} to your own server, or set "
            f"{ACTIVE_PROFILE_ENV}=commercial and {ALLOW_COMMERCIAL_EGRESS_ENV}=1. Profile "
            f"'{deployment_profile_name()}' forbids sending source code to a hosted model "
            "API or an unreadable address."
        )
    return endpoint_api_key(url, key, setting)


def require_sendable_key(name: str, key: str) -> None:
    """Refuse a key that no request header can hold. The message does not show it."""
    if re.search(r"[^\t -~]|[\t ]$", key):
        raise ModelEndpointRefused(
            f"Set {name} to the key alone. It ends in a space or tab, or contains a line break "
            "or another character that a request header cannot hold, so nothing was sent."
        )


def voyage_api_key() -> Optional[str]:
    """Return the Voyage key, or ``None`` when neither of its variables is set.

    The Voyage client would read ``VOYAGE_API_KEY`` and ``VOYAGE_API_KEY_PATH`` by itself,
    and would send source text even with an empty key. So both are read and checked here.
    """
    setting, key = "VOYAGE_API_KEY", os.environ.get("VOYAGE_API_KEY")
    if not key and (path := os.environ.get("VOYAGE_API_KEY_PATH")):
        setting = "VOYAGE_API_KEY_PATH"
        try:
            key = Path(path).read_text(encoding="utf-8").strip()
        except OSError, ValueError:
            key = ""
    if key is None:
        return None
    if hosted_api_key(key):
        key = key.strip()
        require_sendable_key(setting, key)
        return key
    value = "a real key" if setting == "VOYAGE_API_KEY" else "a readable file with a real key"
    raise ModelEndpointRefused(
        f"Set {setting} to {value}. The key is blank or a placeholder, "
        "so nothing was sent to Voyage."
    )


def learned_models_allowed(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return ``True`` unless the profile is EXPLICITLY ``lexical_only``.

    ``lexical_only`` is the only *known* profile that forbids ALL learned
    providers and rerankers (BM25 / symbol search only). When the profile is
    unset (legacy) or set to any learned-model profile, learned providers are
    permitted. An unknown explicit profile name is treated as forbidding learned
    models (fail-closed), symmetric with :func:`commercial_egress_allowed`; use
    :func:`resolve_active_deployment_profile` when a raising contract check is
    desired.
    """
    profile_name = deployment_profile_name(env)
    if profile_name is None:
        return True  # LEGACY: unset -> allow.
    try:
        profile = _coerce_profile(profile_name)
    except ValueError:
        return False  # Unknown explicit profile: fail closed.
    return profile is not DeploymentProfile.LEXICAL_ONLY


class DecisionMode(str, Enum):
    """Requested behavior, independent of permission and calibration."""

    OFF = "off"
    SHADOW = "shadow"
    ENFORCE = "enforce"


def _decision_mode(variable: str) -> DecisionMode:
    try:
        return DecisionMode(os.environ.get(variable, "off"))
    except ValueError:
        return DecisionMode.OFF


def summary_decision_mode() -> DecisionMode:
    """Read the opt-in on each use so a running worker observes revocation."""
    return _decision_mode("MCP_SUMMARY_DECISIONS")


def role_decision_mode() -> DecisionMode:
    """Read the independent, default-off role ranking opt-in."""
    return _decision_mode("MCP_ROLE_DECISIONS")


def _jev_allowed(provider_variable: str) -> bool:
    return (
        os.environ.get(provider_variable, "typesafeai") == "typesafeai"
        and os.environ.get(ACTIVE_PROFILE_ENV) == DeploymentProfile.COMMERCIAL.value
        and os.environ.get(ALLOW_COMMERCIAL_EGRESS_ENV) == "1"
        and commercial_egress_allowed()
        and learned_models_allowed()
    )


def summary_decisions_allowed(mode: DecisionMode) -> bool:
    """Require unchanged mode and explicit permission even for shadow traffic."""
    return (
        mode is not DecisionMode.OFF
        and summary_decision_mode() is mode
        and _jev_allowed("MCP_SUMMARY_DECISION_PROVIDER")
    )


def summary_decisions_enabled(mode: DecisionMode) -> bool:
    """Admit local enforce on its opt-in alone. Shadow sends source and keeps every gate."""
    if mode is DecisionMode.ENFORCE:
        return summary_decision_mode() is mode
    return summary_decisions_allowed(mode)


def role_decisions_allowed(mode: DecisionMode) -> bool:
    """Recheck the requested mode and all egress gates, including in shadow."""
    return (
        mode is not DecisionMode.OFF
        and role_decision_mode() is mode
        and _jev_allowed("MCP_ROLE_DECISION_PROVIDER")
    )


@dataclass(frozen=True)
class InferencePolicy:
    """Effective startup flags. An unspecified reranker preserves each caller's default."""

    lexical_only: bool
    semantic_search_enabled: bool
    semantic_strict_mode: bool
    reranking_enabled: bool
    reranker_type: Optional[str]


def resolve_inference_policy() -> InferencePolicy:
    """Resolve startup switches without importing checkout paths into stateless callers."""
    semantic = prefixed_env_value("SEMANTIC_SEARCH_ENABLED")
    strict = prefixed_env_value("SEMANTIC_STRICT_MODE")
    reranking = prefixed_env_value("RERANKING_ENABLED")
    reranker = (prefixed_env_value("RERANKER_TYPE") or "").strip().lower() or None
    name = deployment_profile_name()
    lexical_only = name is not None and _coerce_profile(name) is DeploymentProfile.LEXICAL_ONLY
    if lexical_only:
        for key, requested in (
            ("SEMANTIC_SEARCH_ENABLED", _env_truthy(semantic)),
            ("SEMANTIC_STRICT_MODE", _env_truthy(strict)),
            ("RERANKING_ENABLED", _env_truthy(reranking)),
            ("RERANKER_TYPE", reranker not in (None, "none")),
        ):
            if requested:
                raise ValueError(
                    f"{ACTIVE_PROFILE_ENV}=lexical_only conflicts with {key}. "
                    "Disable it or select a compatible deployment profile."
                )
        reranker = "none"

    return InferencePolicy(
        lexical_only=lexical_only,
        semantic_search_enabled=not lexical_only
        and (semantic is None or semantic.lower() == "true"),
        semantic_strict_mode=(strict or "").lower() == "true",
        reranking_enabled=(reranking or "").lower() == "true",
        reranker_type=reranker,
    )


@dataclass(frozen=True)
class DegradationDiagnostic:
    """Structured diagnostic describing the ACTUAL path a resolution took.

    ``degraded`` is ``True`` when the requested profile's provider was
    unavailable and the resolver fell back. The diagnostic always names both the
    failed component and the requested/active profiles so an operator can see the
    real path taken. ``collection_mutated`` documents the invariant that a
    provider outage must never mutate collection metadata (this resolver never
    touches a collection; INFERSAFE's fail-closed ``ensure_qdrant_collection``
    enforces the same on the write path).
    """

    requested_profile: DeploymentProfile
    active_profile: DeploymentProfile
    degraded: bool
    failed_component: Optional[str]
    reason: Optional[str]
    actual_path: str
    collection_mutated: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "requested_profile": self.requested_profile.value,
            "active_profile": self.active_profile.value,
            "degraded": self.degraded,
            "failed_component": self.failed_component,
            "reason": self.reason,
            "actual_path": self.actual_path,
            "collection_mutated": self.collection_mutated,
        }


def apply_degradation_policy(
    contract: DeploymentProfileContract,
    *,
    probe: Optional[Callable[[], None]] = None,
) -> Tuple[DeploymentProfileContract, DegradationDiagnostic]:
    """Apply the documented degradation policy for a resolved profile.

    The policy: probe the profile's inference provider; if it is unavailable,
    degrade to the profile's declared ``fallback_profile`` (always the
    dependency-free ``lexical_only`` for learned-model profiles) and emit a
    diagnostic naming the failed component and the actual path taken. A provider
    outage NEVER escalates into a commercial-egress profile, and this function
    performs NO collection mutation (no create/recreate) — it is pure config
    resolution, composing with INFERSAFE's fail-closed collection lifecycle.

    Args:
        contract: The already-resolved profile contract (from
            :func:`resolve_deployment_profile`).
        probe: Optional zero-arg callable that raises when the profile's provider
            is unavailable. When ``None``, the profile is assumed healthy.

    Returns:
        ``(active_contract, diagnostic)``. On success ``active_contract`` is the
        input contract; on degradation it is the fallback contract.
    """
    component = contract.embedding_provider or contract.reranker_path.value

    if probe is None:
        return contract, DegradationDiagnostic(
            requested_profile=contract.profile,
            active_profile=contract.profile,
            degraded=False,
            failed_component=None,
            reason=None,
            actual_path=f"{contract.profile.value} (provider assumed available)",
            collection_mutated=False,
        )

    try:
        probe()
    except Exception as exc:  # noqa: BLE001 - policy degrades on any provider fault
        fallback = contract.fallback_profile or DeploymentProfile.LEXICAL_ONLY
        fallback_contract = DEPLOYMENT_PROFILES[fallback]
        # Invariant: degradation must never escalate into commercial egress.
        if fallback_contract.commercial_egress:
            raise AssertionError("degradation fallback must never be a commercial-egress profile")
        actual_path = (
            f"{contract.profile.value} -> {fallback.value} "
            f"(component '{component}' unavailable)"
        )
        return fallback_contract, DegradationDiagnostic(
            requested_profile=contract.profile,
            active_profile=fallback,
            degraded=True,
            failed_component=component,
            reason=f"{type(exc).__name__}: {exc}",
            actual_path=actual_path,
            collection_mutated=False,
        )

    return contract, DegradationDiagnostic(
        requested_profile=contract.profile,
        active_profile=contract.profile,
        degraded=False,
        failed_component=None,
        reason=None,
        actual_path=f"{contract.profile.value} (provider available)",
        collection_mutated=False,
    )


# Global settings instance
_settings: Optional[Settings] = None


def get_settings() -> Settings:
    """
    Get application settings singleton.

    Returns:
        Settings: Application settings instance
    """
    global _settings
    if _settings is None:
        _settings = Settings.from_environment()
    return _settings


def reload_settings() -> Settings:
    """
    Reload settings from environment variables.

    Returns:
        Settings: New settings instance
    """
    global _settings
    _settings = Settings.from_environment()
    return _settings
