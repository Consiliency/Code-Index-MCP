"""CLI commands for metadata-only GitHub issue history ingestion."""

from __future__ import annotations

import json
import re
from contextlib import closing
from pathlib import Path

import click

from mcp_server.config.index_config import indexing_disabled, indexing_disabled_message
from mcp_server.config.index_folder import keep_out_of_git
from mcp_server.core.repo_context import RepoContext
from mcp_server.core.repo_resolver import RepositoryMutationDisabled, RepositoryMutationOwnerChanged
from mcp_server.health.repository_readiness import ReadinessClassifier, RepositoryReadinessState
from mcp_server.indexing.github_issues import (
    GitHubIssueFetchOptions,
    fetch_github_issues,
    normalize_github_issue,
)
from mcp_server.indexing.source_metadata import HistoryIssueRecord
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.storage.store_registry import StoreRegistry
from mcp_server.utils.subprocess_env import get_command_availability

_UNCONFIRMED = (
    "History import could not be confirmed. Check repository status and rebuild if needed."
)


def _store_local(
    registry: RepositoryRegistry, cwd: Path, records: list[HistoryIssueRecord]
) -> dict:
    """Keep registration from claiming current.db during a legacy import."""
    index_path = cwd / ".mcp-index" / "current.db"
    with registry._transaction():
        target = ReadinessClassifier.classify_path(registry, cwd)
        if (
            target.state != RepositoryReadinessState.UNREGISTERED_REPOSITORY
            or target.repository_id is not None
            or index_path.parent.is_symlink()
            or index_path.is_symlink()
            or (index_path.exists() and index_path.stat().st_nlink != 1)
            or any(Path(info.index_path).resolve() == index_path for info in registry.list_all())
        ):
            raise click.ClickException(
                "History destination changed or is registered. Retry from the checkout."
            )
        index_path.parent.mkdir(parents=True, exist_ok=True)
        keep_out_of_git(index_path.parent)
        with closing(SQLiteStore(str(index_path))) as store:
            with store._get_connection():
                row = store.get_repository(str(cwd))
                repository_id = row["id"] if row else store.create_repository(str(cwd), cwd.name)
                summary = store.upsert_history_issue_documents(repository_id, records)
    return {**summary, "storage_surface": ".mcp-index/current.db"}


def _import_history(options: GitHubIssueFetchOptions) -> dict:
    from mcp_server.client import open_client

    cwd = Path.cwd().resolve()
    registry = RepositoryRegistry()
    target = ReadinessClassifier.classify_path(registry, cwd)
    local = (
        target.state == RepositoryReadinessState.UNREGISTERED_REPOSITORY
        and target.repository_id is None
    )
    owner = registry.get(target.repository_id) if target.repository_id else None
    if owner is not None and indexing_disabled(owner.path):
        raise click.ClickException(indexing_disabled_message(owner.path))
    if not local and not target.ready:
        raise click.ClickException(
            f"History requires a ready registered checkout ({target.state.value}). "
            "Check the tracked branch and sync first."
        )
    if not local and (owner is None or not cwd.is_relative_to(Path(owner.path).resolve())):
        raise click.ClickException("Could not identify the registered checkout.")

    binding = StoreRegistry.binding(owner) if owner else None

    try:
        records = [
            normalize_github_issue(
                issue, repo=options.repo, include_body_learnings=options.include_body_learnings
            )
            for issue in fetch_github_issues(options)
        ]
        if any(record["number"] <= 0 for record in records):
            raise ValueError("Invalid GitHub issue number")
    except Exception:
        # gh errors can include its raw response or credentials.
        raise click.ClickException("Could not fetch issue metadata. Check gh and --repo.") from None

    if owner is None:
        return {**_store_local(registry, cwd, records), "fetched": len(records)}

    def write(stage: RepoContext) -> dict:
        if not stage.staging:
            raise RuntimeError("History requires an unpublished generation")
        store = stage.sqlite_store
        root = Path(stage.registry_entry.path).resolve()
        row = store.get_repository(str(root))
        repository_id = (
            row["id"]
            if row
            else store.ensure_repository_row(
                root, name=stage.registry_entry.name, metadata={"repo_id": stage.repo_id}
            )
        )
        summary = store.upsert_history_issue_documents(repository_id, records)
        return {**summary, "index_generation": stage.registry_entry.index_generation}

    # Fetch outside writer admission. Recheck ownership before staging and
    # require the new published generation to resolve before reporting success.
    with open_client(workspace_root=cwd, registry_path=registry.registry_path) as client:
        resolver = client.repo_resolver
        current = resolver.resolve_ready(cwd)
        if (
            current is None
            or current.repo_id != owner.repository_id
            or current.sqlite_store.registry_binding != binding
        ):
            raise click.ClickException(
                "History destination changed during fetch. Retry the import."
            )
        if not records:
            return {
                "fetched": 0,
                "stored": 0,
                "skipped": 0,
                "storage_surface": "registered_generation",
                "index_generation": owner.index_generation,
            }
        summary = resolver.mutate(current, write, writes_vectors=False)
        published = resolver.resolve_ready(cwd)
        if (
            published is None
            or published.repo_id != owner.repository_id
            or published.registry_entry.registration_id != owner.registration_id
            or published.registry_entry.index_generation != summary["index_generation"]
            or published.registry_entry.index_generation == owner.index_generation
        ):
            raise click.ClickException("Could not confirm the published history generation.")
    return {**summary, "storage_surface": "registered_generation", "fetched": len(records)}


@click.group()
def history() -> None:
    """Manage metadata-only historical issue ingestion."""


@history.command("ingest")
@click.option("--repo", "github_repo", required=True, help="GitHub owner/repo to ingest from.")
@click.option("--label", "labels", multiple=True, help="Repeatable GitHub label allowlist.")
@click.option("--since", help="Inclusive updated-date lower bound (YYYY-MM-DD).")
@click.option("--until", help="Inclusive updated-date upper bound (YYYY-MM-DD).")
@click.option(
    "--state",
    type=click.Choice(["open", "closed", "all"], case_sensitive=False),
    default="all",
    show_default=True,
    help="Issue state filter passed to gh issue list.",
)
@click.option(
    "--include-body-learnings",
    is_flag=True,
    default=False,
    help="Allow body-derived learning extraction without persisting raw issue bodies.",
)
def ingest_history(
    github_repo: str,
    labels: tuple[str, ...],
    since: str | None,
    until: str | None,
    state: str,
    include_body_learnings: bool,
) -> None:
    """Import issue metadata into the checkout containing the working directory.

    A registered checkout must be ready. Unregistered directories use
    .mcp-index/current.db locally. --repo selects the GitHub source.
    """
    availability = get_command_availability("gh")
    options = GitHubIssueFetchOptions(
        repo=github_repo,
        labels=tuple(labels),
        since=since,
        until=until,
        state=state.lower(),
        include_body_learnings=include_body_learnings,
    )

    if not re.fullmatch(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+", github_repo):
        raise click.BadParameter("Expected owner/repo.", param_hint="--repo")
    try:
        write_summary = _import_history(options)
    except click.ClickException:
        raise
    except RepositoryMutationDisabled as exc:
        raise click.ClickException(str(exc)) from None
    except RepositoryMutationOwnerChanged as exc:
        # Set only when semantic work alone stopped the import; free of payloads.
        problem = exc.sync.semantic_incomplete
        if not problem:
            raise click.ClickException(_UNCONFIRMED) from None
        raise click.ClickException(
            "Nothing was imported, because the vectors of this index could not be carried over: "
            f"{problem['error']}. The current index stays in use. Fix the cause and retry."
        ) from None
    except Exception:
        raise click.ClickException(_UNCONFIRMED) from None

    click.echo(
        json.dumps(
            {
                "repo": github_repo,
                "filters": {
                    "labels": list(labels),
                    "since": since,
                    "until": until,
                    "state": state.lower(),
                },
                "gh": {
                    "available": availability.available,
                    "resolved_path": availability.resolved_path,
                },
                "include_body_learnings": include_body_learnings,
                "fetched_count": write_summary["fetched"],
                "stored_count": write_summary["stored"],
                "skipped_count": write_summary["skipped"],
                "storage_surface": write_summary["storage_surface"],
                "index_generation": write_summary.get("index_generation"),
                "redaction_posture": "metadata_only",
            },
            indent=2,
        )
    )
