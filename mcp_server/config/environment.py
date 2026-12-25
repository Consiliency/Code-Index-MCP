"""
Environment detection and management for production deployments.
"""

import logging
import os
from enum import Enum
from pathlib import Path
from typing import Mapping, Optional

from dotenv import dotenv_values, load_dotenv

logger = logging.getLogger(__name__)

_DOTENV_LOADED = False
REPO_REGISTRY_ENV = "MCP_REPO_REGISTRY"
ACTIVE_PROFILE_ENV = "MCP_DEPLOYMENT_PROFILE"
LEXICAL_ONLY_PROFILE = "lexical_only"

# Same switch and truthy values python-dotenv itself uses; checked here so it
# also works with python-dotenv releases that predate it.
DOTENV_DISABLED_ENV = "PYTHON_DOTENV_DISABLED"
_DOTENV_DISABLED_VALUES = frozenset({"1", "true", "t", "yes", "y"})


def local_env_files_disabled() -> bool:
    """Return True when ``PYTHON_DOTENV_DISABLED`` turns local env file loading off."""
    return os.getenv(DOTENV_DISABLED_ENV, "").strip().casefold() in _DOTENV_DISABLED_VALUES


def load_local_env_files() -> None:
    """Load local env files once. The CLI, both servers and the client all use this.

    Copies ``.env.local``, ``.env`` and ``.env.native`` from the root of the
    checkout this package runs from into ``os.environ``. The first value wins,
    and a value already set is never overridden. The current folder and parent
    folders are not searched, so a ``.env`` in an indexed repository has no
    effect. Set
    ``PYTHON_DOTENV_DISABLED=1`` to skip the load; the test suite does so in
    ``tests/conftest.py`` so that the tracked ``.env.native`` cannot leak into
    a test process. A skipped load is not recorded as done, so clearing the
    variable later lets the next call load the files.
    """
    global _DOTENV_LOADED

    if _DOTENV_LOADED or local_env_files_disabled():
        return

    repo_root = Path(__file__).resolve().parents[2]
    for name in (".env.local", ".env", ".env.native"):
        env_path = repo_root / name
        if not env_path.exists():
            continue
        registry_was_set = REPO_REGISTRY_ENV in os.environ
        profile = (deployment_profile_name() or "").strip().lower()
        if name == ".env.native" and profile == LEXICAL_ONLY_PROFILE:
            # The tracked native file supplies the legacy semantic default.
            # It must not turn an explicit profile into a conflicting request.
            # Process, .env.local and .env values retain their precedence.
            for key, value in dotenv_values(env_path).items():
                if key != "SEMANTIC_SEARCH_ENABLED" and value is not None:
                    os.environ.setdefault(key, value)
        else:
            load_dotenv(env_path, override=False)
        if not registry_was_set and os.environ.get(REPO_REGISTRY_ENV):
            # Relative to the file, not to whichever repository a command runs in.
            registry = repo_root / Path(os.environ[REPO_REGISTRY_ENV]).expanduser()
            os.environ[REPO_REGISTRY_ENV] = str(registry)
            logger.warning("MCP_REPO_REGISTRY is %s, set in %s", registry, env_path)

    _DOTENV_LOADED = True


def repo_registry_path() -> Path:
    """Return the registry that the CLI, the servers and the client share by default."""
    load_local_env_files()
    configured = os.environ.get(REPO_REGISTRY_ENV)
    return Path(configured) if configured else Path.home() / ".mcp" / "repository_registry.json"


class Environment(str, Enum):
    """Supported deployment environments."""

    DEVELOPMENT = "development"
    TESTING = "testing"
    STAGING = "staging"
    PRODUCTION = "production"


def get_environment(env: Optional[Mapping[str, str]] = None) -> Environment:
    """
    Get the current environment from environment variables.

    Returns:
        Environment: Current deployment environment

    Environment Variables:
        MCP_ENVIRONMENT: Explicit environment setting
        NODE_ENV: Node.js style environment (fallback)
        ENVIRONMENT: Generic environment variable (fallback)
    """
    # Check explicit MCP environment variable first
    environ = os.environ if env is None else env
    env_str = environ.get("MCP_ENVIRONMENT")

    # Fallback to common environment variables
    if not env_str:
        env_str = environ.get("NODE_ENV")
    if not env_str:
        env_str = environ.get("ENVIRONMENT")
    if not env_str:
        env_str = environ.get("ENV")

    # Default to development if not set
    if not env_str:
        env_str = "development"

    # Normalize common variations
    env_str = env_str.lower().strip()

    # Map common variations to standard values
    env_mapping = {
        "dev": Environment.DEVELOPMENT,
        "development": Environment.DEVELOPMENT,
        "local": Environment.DEVELOPMENT,
        "test": Environment.TESTING,
        "testing": Environment.TESTING,
        "tests": Environment.TESTING,
        "stage": Environment.STAGING,
        "staging": Environment.STAGING,
        "pre-prod": Environment.STAGING,
        "preprod": Environment.STAGING,
        "prod": Environment.PRODUCTION,
        "production": Environment.PRODUCTION,
        "live": Environment.PRODUCTION,
    }

    return env_mapping.get(env_str, Environment.DEVELOPMENT)


def is_production() -> bool:
    """Check if running in production environment."""
    return get_environment() == Environment.PRODUCTION


def is_development() -> bool:
    """Check if running in development environment."""
    return get_environment() == Environment.DEVELOPMENT


def is_testing() -> bool:
    """Check if running in testing environment."""
    return get_environment() == Environment.TESTING


def is_staging() -> bool:
    """Check if running in staging environment."""
    return get_environment() == Environment.STAGING


def require_production() -> None:
    """
    Raise an error if not running in production.

    Raises:
        RuntimeError: If not in production environment
    """
    if not is_production():
        raise RuntimeError(
            f"This operation requires production environment. "
            f"Current environment: {get_environment().value}"
        )


def require_non_production() -> None:
    """
    Raise an error if running in production.

    Raises:
        RuntimeError: If in production environment
    """
    if is_production():
        raise RuntimeError("This operation is not allowed in production environment")


def get_environment_prefix(env: Optional[Mapping[str, str]] = None) -> str:
    """
    Get environment variable prefix for current environment.

    Returns:
        str: Environment variable prefix (e.g., 'MCP_PROD_', 'MCP_DEV_')
    """
    environment = get_environment(env)
    prefixes = {
        Environment.DEVELOPMENT: "MCP_DEV_",
        Environment.TESTING: "MCP_TEST_",
        Environment.STAGING: "MCP_STAGE_",
        Environment.PRODUCTION: "MCP_PROD_",
    }
    return prefixes[environment]


def deployment_profile_name(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Read the active profile without loading files or applying a contract default."""
    environ = os.environ if env is None else env
    prefix = get_environment_prefix(environ)
    # Accept both get_env_var's full-key prefix and MCP_<env>_DEPLOYMENT_PROFILE.
    for key in (prefix + ACTIVE_PROFILE_ENV, prefix + "DEPLOYMENT_PROFILE", ACTIVE_PROFILE_ENV):
        if key in environ:
            return environ[key]
    return None


def prefixed_env_value(key: str) -> Optional[str]:
    """Read the active environment's override or the generic key without loading files."""
    if key == ACTIVE_PROFILE_ENV:
        return deployment_profile_name()
    return os.environ.get(get_environment_prefix() + key, os.environ.get(key))


def get_env_var(key: str, default: Optional[str] = None, required: bool = False) -> Optional[str]:
    """
    Get environment variable with environment-specific prefix support.

    Args:
        key: Environment variable key
        default: Default value if not found
        required: Whether the variable is required

    Returns:
        str: Environment variable value

    Raises:
        ValueError: If required variable is not found

    Example:
        # In production, looks for MCP_PROD_SECRET_KEY, then SECRET_KEY
        secret = get_env_var("SECRET_KEY", required=True)
    """
    load_local_env_files()

    value = prefixed_env_value(key)

    # Use default if provided
    if value is None:
        value = default

    # Check if required
    if required and value is None:
        prefixed_key = get_environment_prefix() + key
        raise ValueError(f"Required environment variable not found: {prefixed_key} or {key}")

    return value
