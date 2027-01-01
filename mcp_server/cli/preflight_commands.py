"""CLI preflight checks for safe MCP usage."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional

import click

from mcp_server.config.index_config import indexing_disabled, indexing_disabled_message
from mcp_server.config.index_folder import UNTRACK_INDEX_COMMAND, tracked_index_message
from mcp_server.config.settings import get_settings
from mcp_server.core.repo_resolver import _find_git_root
from mcp_server.health.repo_status import failed_build_advice
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadinessState,
    _git_state,
    recorded_refusal,
)
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.index_discovery import IndexDiscovery
from mcp_server.utils.subprocess_env import get_full_env

from .artifact_commands import (
    _get_artifact_identity,
    _get_git_ref_info,
    _get_local_drift,
    _verify_local_index_restored,
)

# The states that a full rebuild repairs. The shared advice names the MCP tool ``reindex``,
# which is not a shell command.
_REBUILD_STATES = {
    RepositoryReadinessState.MISSING_INDEX,
    RepositoryReadinessState.INDEX_EMPTY,
    RepositoryReadinessState.CORRUPT_SQLITE,
    RepositoryReadinessState.MISSING_SCHEMA,
    RepositoryReadinessState.MISSING_PROVENANCE,
    RepositoryReadinessState.SCHEME_MISMATCH,
}


@dataclass
class PreflightCheck:
    level: str
    message: str
    command: Optional[str] = None


@dataclass
class PreflightResult:
    status: str
    checks: List[PreflightCheck]


def _get_upstream_ref() -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            capture_output=True,
            text=True,
            check=True,
            env=get_full_env(),
        )
        return result.stdout.strip()
    except Exception:
        return None


def _get_ahead_behind(upstream_ref: str) -> tuple[int, int]:
    try:
        result = subprocess.run(
            ["git", "rev-list", "--left-right", "--count", f"HEAD...{upstream_ref}"],
            capture_output=True,
            text=True,
            check=True,
            env=get_full_env(),
        )
        ahead_str, behind_str = result.stdout.strip().split()
        return int(ahead_str), int(behind_str)
    except Exception:
        return 0, 0


def _index_schema(path: Path) -> Optional[str]:
    """Return the schema of an index without changing it.

    That is "" for a file that is damaged or no index, and None if it cannot be read now.
    """
    # ``immutable`` also keeps SQLite from adding files, but it would ignore pending writes.
    mode = "mode=ro" if Path(f"{path}-wal").exists() else "mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?{mode}", uri=True)) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
            if "files" not in tables:
                return ""
            if "schema_version" not in tables:
                return "unknown"
            version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    except sqlite3.OperationalError:
        return None  # Locked, or the folder may not be read.
    except sqlite3.Error:
        return ""
    return "unknown" if version is None else str(version)


def _after_edits(rebuild: str, root: Path) -> str:
    """Return the command for a rebuild, which is refused while there are tracked edits."""
    _, _, clean = _git_state(root)
    return rebuild if clean else f"Commit or discard tracked edits, then run: {rebuild}"


def _startup_schema_check() -> Optional[PreflightCheck]:
    """Report the unregistered index of this checkout if the gateway cannot use it."""
    settings = get_settings()
    discovery = IndexDiscovery(Path.cwd())
    if not discovery.is_index_enabled():
        return None
    required = settings.index_schema_version
    refused = damaged = None
    for path in discovery.get_index_candidates():
        found = _index_schema(path) if path.is_file() else None
        if found is None:
            continue
        if path.is_relative_to(Path.cwd()):
            path = path.relative_to(Path.cwd())
        if not found:
            damaged = damaged or path
            continue
        manifest = discovery.read_index_manifest(path)
        found = manifest.schema_version if manifest else found
        if found == required or not settings.strict_index_compatibility:
            return None  # The gateway uses this one.
        refused = refused or (path, found)
    command = _after_edits(
        "mcp-index repository register . && mcp-index repository sync --force-full", Path.cwd()
    )
    if refused is None:
        if damaged is None:
            return None
        return PreflightCheck(
            level="warning",
            message=f"The gateway cannot use {damaged} at startup: it is damaged or no index.",
            command=command,
        )
    reason = ""
    if required != str(SQLiteStore.SCHEMA_VERSION):
        command = "unset INDEX_SCHEMA_VERSION"
        reason = " No rebuild can produce the schema that INDEX_SCHEMA_VERSION names."
    return PreflightCheck(
        level="warning",
        message=(
            f"The gateway refuses {refused[0]} at startup: it has index schema {refused[1]}, "
            f"and schema {required} is required.{reason}"
        ),
        command=command,
    )


def _registration(checkout: Path) -> Any:
    """Return this checkout's entry in the registry, or None."""
    try:
        repo_info = RepositoryRegistry().get_repository_by_path(str(checkout))
        # Not a repository around this one, as for a submodule or a nested clone.
        if repo_info is not None and Path(repo_info.path).resolve() == checkout.resolve():
            return repo_info
    except Exception:
        pass  # The readiness check below reports the reason.
    return None


def _obstacle(registration: Any) -> Optional[str]:
    """What to change before a command can update this registered index, if anything."""
    if registration is None:
        return None
    if indexing_disabled(registration.path):
        return indexing_disabled_message(registration.path)
    try:
        readiness = ReadinessClassifier.classify_registered(registration)
    except Exception:
        return None  # The readiness check below reports the reason.
    if readiness.build_refused or readiness.state in {
        RepositoryReadinessState.WRONG_BRANCH,
        RepositoryReadinessState.UNREGISTERED_REPOSITORY,  # No branch is checked out.
    }:
        return readiness.remediation
    return None if readiness.rebuild else recorded_refusal(registration)


def run_preflight() -> PreflightResult:
    checks: List[PreflightCheck] = []
    git_info = _get_git_ref_info()
    artifact_identity = _get_artifact_identity()

    if not git_info.get("head"):
        checks.append(
            PreflightCheck(
                level="warning",
                message="Not inside a git repository or git metadata is unavailable.",
            )
        )
        return PreflightResult(status="warning", checks=checks)

    upstream_ref = _get_upstream_ref()
    if upstream_ref:
        ahead, behind = _get_ahead_behind(upstream_ref)
        if behind > 0:
            checks.append(
                PreflightCheck(
                    level="warning",
                    message=f"Current branch is behind {upstream_ref} by {behind} commit(s).",
                    command="git pull --rebase",
                )
            )
        elif ahead > 0:
            checks.append(
                PreflightCheck(
                    level="info",
                    message=f"Current branch is ahead of {upstream_ref} by {ahead} commit(s).",
                )
            )
    else:
        checks.append(
            PreflightCheck(
                level="info",
                message="No upstream remote is configured for the current branch.",
            )
        )

    checkout = _find_git_root(Path.cwd()) or Path.cwd()
    if tracked := tracked_index_message(checkout):
        checks.append(
            PreflightCheck(
                level="warning",
                message=f"{tracked} To stop tracking it, run the next command in {checkout}, then commit.",
                command=UNTRACK_INDEX_COMMAND,
            )
        )

    restored = _verify_local_index_restored()
    registration = _registration(checkout)
    obstacle = _obstacle(registration)
    if not restored and not (
        registration is not None and Path(registration.index_path or "").is_file()
    ):
        checks.append(
            PreflightCheck(
                level="warning",
                message="Local runtime index files are missing.",
                command=obstacle or "mcp-index artifact pull --latest",
            )
        )
    elif restored:  # Readiness below covers an index that this machine built.
        artifact_commit = artifact_identity.get("commit")
        head = git_info.get("head")
        if artifact_commit and head and artifact_commit != head:
            checks.append(
                PreflightCheck(
                    level="warning",
                    message="Restored artifact commit differs from local HEAD.",
                    command=obstacle or "mcp-index artifact sync",
                )
            )
        try:
            detector, changes = _get_local_drift()
        except OSError, subprocess.SubprocessError:
            changes = []
            checks.append(
                PreflightCheck(
                    level="warning",
                    message=(
                        "The restored artifact could not be compared with this checkout, "
                        "for example because its commit is not here."
                    ),
                    command="git fetch",
                )
            )
        if changes:
            mode = (
                "incremental reconcile" if detector.should_use_incremental(changes) else "rebuild"
            )
            checks.append(
                PreflightCheck(
                    level="warning",
                    message=f"Local runtime index has drift relative to the working tree ({len(changes)} change(s)).",
                    command=obstacle
                    or (
                        "mcp-index artifact sync"
                        if mode == "incremental reconcile"
                        else _after_edits("mcp-index repository sync --force-full", Path.cwd())
                    ),
                )
            )

    try:
        registry = RepositoryRegistry()
        repo_info = registry.get_repository_by_path(str(Path.cwd()))
        if repo_info is None:
            # A registered index is upgraded when it is opened, so only this one is refused.
            if schema_check := _startup_schema_check():
                checks.append(schema_check)
        else:
            readiness = ReadinessClassifier.classify_registered(
                repo_info, requested_path=Path.cwd()
            )
            if readiness.ready:
                if advice := failed_build_advice(repo_info, readiness):
                    checks.append(PreflightCheck(level="warning", message=advice))
            else:
                rebuild = readiness.state in _REBUILD_STATES
                # The other stale case is tracked edits, which no build repairs.
                behind = (
                    readiness.state is RepositoryReadinessState.STALE_COMMIT
                    and readiness.current_commit != readiness.last_indexed_commit
                )
                command = readiness.remediation
                if (rebuild or behind) and not readiness.rebuild:
                    root = getattr(repo_info, "path", ".")
                    if indexing_disabled(root):
                        command = indexing_disabled_message(root)
                    elif rebuild:
                        command = _after_edits("mcp-index repository sync --force-full", Path(root))
                        if refused := recorded_refusal(repo_info):
                            command = f"{refused} Then: {command}"
                checks.append(
                    PreflightCheck(
                        level="warning",
                        message=f"Registered repository readiness is {readiness.state.value}.",
                        command=command,
                    )
                )
    except Exception as exc:
        checks.append(
            PreflightCheck(
                level="warning",
                message=f"Index readiness could not be checked ({type(exc).__name__}).",
            )
        )

    status = "ready"
    if any(check.level == "warning" for check in checks):
        status = "warning"
    return PreflightResult(status=status, checks=checks)


def format_preflight_report(result: PreflightResult) -> List[str]:
    if not result.checks:
        return [
            "✅ Preflight ready: repo, artifact baseline, and local runtime state look current."
        ]

    lines = [f"Preflight status: {result.status}"]
    for check in result.checks:
        prefix = {"info": "ℹ️", "warning": "⚠️", "error": "❌"}.get(check.level, "-")
        lines.append(f"{prefix} {check.message}")
        if check.command:
            lines.append(f"   Next: {check.command}")
    return lines


def run_startup_preflight() -> PreflightResult:
    return run_preflight()


@click.command("preflight")
def preflight() -> None:
    """Check repository and artifact readiness before starting MCP."""
    for line in format_preflight_report(run_preflight()):
        click.echo(line, file=sys.stdout)


def _load_env_file(path: Path) -> dict:
    """Parse a simple KEY=VALUE env file; ignores blank lines and comments."""
    env: dict = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    return env


def _build_security_config_from_env(env: dict):
    from mcp_server.security.models import SecurityConfig

    jwt_secret = env.get("JWT_SECRET_KEY", "")
    cors_raw = env.get("CORS_ORIGINS", "").strip()
    cors_origins = [o.strip() for o in cors_raw.split(",") if o.strip()] if cors_raw else []
    return SecurityConfig(
        jwt_secret_key=jwt_secret,
        rate_limit_requests=int(env.get("RATE_LIMIT_REQUESTS", "100")),
        cors_origins=cors_origins,
    )


@click.command("preflight_env")
@click.argument("env_file", type=click.Path(exists=True, dir_okay=False, readable=True))
def preflight_env(env_file: str) -> None:
    """Validate ENV_FILE against gateway production-config rules.

    Exits 0 if no fatal errors are found; exits 1 if any fatal errors are found.
    Errors and warnings are written to stderr.
    """
    from mcp_server.config.validation import (
        render_validation_errors_to_stderr,
        validate_production_config,
    )

    path = Path(env_file)
    env = _load_env_file(path)
    environment = env.get("MCP_ENVIRONMENT", "development")

    # Load env file vars into os.environ so validate_production_config can read them;
    # save originals to restore afterward, avoiding test-process pollution.
    original: dict = {}
    for k, v in env.items():
        original[k] = os.environ.get(k)
        os.environ[k] = v

    try:
        try:
            config = _build_security_config_from_env(env)
        except Exception as exc:
            sys.stderr.write(f"[FATAL] CONFIG_BUILD_ERROR: {exc}\n")
            sys.exit(1)

        errors = validate_production_config(config, environment=environment)
        if errors:
            render_validation_errors_to_stderr(errors)
            if any(e.severity == "fatal" for e in errors):
                sys.exit(1)
    finally:
        for k, v in original.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
