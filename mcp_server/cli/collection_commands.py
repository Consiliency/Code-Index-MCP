"""List and retire vector collections on the configured Qdrant server.

A Qdrant server can hold collections of other projects and other machines. So a
collection counts as retired only with proof that it was created here,
everything else that no index here refers to is reported as unknown, and nothing
is deleted without its exact name.
"""

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import click

from mcp_server.artifacts.semantic_namespace import SemanticNamespaceResolver, vector_creator
from mcp_server.config.env_vars import QdrantAuthConfigError, resolve_qdrant_server_api_key
from mcp_server.config.settings import get_settings, is_server_address, shown_address
from mcp_server.storage.git_index_manager import (
    _GENERATION_PIN_SUFFIX,
    read_retired_vector_namespaces,
)

KEEP, CANDIDATE, UNKNOWN = "keep", "candidate", "unknown"
_TIMEOUT_SECONDS = 30
_LOCK_TIMEOUT_SECONDS = 5
_DELETION_LIST = "pending_vector_deletions"
#: For an index that retention never removes. Only its owner can decide against it.
_STEP = (
    "If you will not go back to that index, move that file and any -wal and -shm file beside "
    "it elsewhere or delete them, then run this again"
)
_GENERATED_NAME = re.compile(r"ci__([0-9a-f]{12})__.+__([a-z0-9-]+)")
#: Names an old plugin wrote: ``code-embeddings-<language>`` and ``typescript-<object id>``.
_OLD_PLUGIN_NAME = re.compile(r"code-embeddings-\w+|typescript-\d{9,}")
_SHARED_WARNING = (
    "Warning: other machines and projects may share this server, and this machine sees only "
    "its own indexes. 'unknown' does not mean unused. A 'candidate' was created here, but a "
    "copy of this index and its registry, here or on another machine, may still use it."
)


@dataclass
class _LocalUse:
    """What the indexes on this machine say about collections."""

    #: Collection name -> (rank, reason); the lowest rank is the strongest claim.
    names: Dict[str, Tuple[int, str]] = field(default_factory=dict)
    #: The same for the last part of a ``ci__`` name, known before any vector is written.
    namespaces: Dict[str, Tuple[int, str]] = field(default_factory=dict)
    #: (namespace, creator) of removed generations, and the creators registered here.
    retired: Set[Tuple[str, str]] = field(default_factory=set)
    creators: Set[str] = field(default_factory=set)
    repositories: Dict[str, str] = field(default_factory=dict)
    #: Collections whose vectors an index only lists for deletion -> that repository.
    replaced: Dict[str, str] = field(default_factory=dict)
    #: Anything that could not be read. Deletion is refused while this is not empty.
    problems: List[str] = field(default_factory=list)

    def classify(self, name: str) -> Tuple[str, str]:
        generated = _GENERATED_NAME.fullmatch(name)
        namespace = generated.group(2) if generated else None
        claims = [
            claim
            for claim in (self.names.get(name), self.namespaces.get(namespace or ""))
            if claim is not None
        ]
        if claims:
            return KEEP, min(claims)[1]
        if any((namespace, creator) in self.retired for creator in self.creators):
            return CANDIDATE, "created on this machine; its index generation was removed"
        if name in self.replaced:
            return UNKNOWN, (
                f"the index of {self.replaced[name]} used it and has replaced it, but nothing "
                "shows that this machine created it; a copy of that index may still use it"
            )
        if generated:
            owner = self.repositories.get(generated.group(1))
            if owner:
                return UNKNOWN, (
                    f"named for {owner}, but no index here refers to it; a machine or "
                    "container with the same path may use it"
                )
            return UNKNOWN, "written for a repository that is not registered here"
        if _OLD_PLUGIN_NAME.fullmatch(name):
            return UNKNOWN, (
                "named like an old plugin's collection; any machine or project may have "
                "written it and may still use it"
            )
        return UNKNOWN, "not a name the current code writes; another program may use it"


@dataclass(frozen=True)
class _Collection:
    name: str
    points: Optional[int]
    vector_size: str
    status: str
    reason: str

    def lines(self) -> str:
        points = "unreadable number of" if self.points is None else str(self.points)
        return (
            f"{_printable(self.name)}\n"
            f"  {points} points, vector size {self.vector_size}\n"
            f"  {self.status}: {self.reason}"
        )


def _printable(name: str) -> str:
    return name if name.isprintable() else ascii(name)


def _registry_paths(extra: Tuple[str, ...]) -> List[Path]:
    """The configured registry, the default one if it exists, and those named by the user."""
    default = Path.home() / ".mcp" / "repository_registry.json"
    configured = os.environ.get("MCP_REPO_REGISTRY")
    paths = [Path(configured) if configured else default, *(Path(path) for path in extra)]
    if default.exists():
        paths.append(default)
    return [*dict.fromkeys(path.resolve() for path in paths)]


def _linked_collections(database: Path) -> Tuple[Set[str], Set[str]]:
    """Collections an index searches, and those it only lists vectors of for deletion.

    A full rebuild lists every vector it replaces, and each generation inherits the list.
    Such a row says that the index no longer needs the vector, so it is no use of the
    collection. The generation that does need it names it itself, and a collection whose
    deletions are still being worked off belongs to a generation with a folder for it.
    """
    # ``immutable`` keeps SQLite from adding files, but it would ignore pending writes.
    mode = "mode=ro" if Path(f"{database}-wal").exists() else "mode=ro&immutable=1"
    uri = f"{database.resolve().as_uri()}?{mode}"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        used, listed = (
            (
                {
                    row[0]
                    for row in connection.execute(f"SELECT DISTINCT collection FROM {table}")
                    if row[0]
                }
                if table in tables
                else set()
            )
            for table in ("semantic_points", _DELETION_LIST)
        )
    return used, listed - used


def _read_index_folder(use: _LocalUse, folder: Path, live: Path, repository: str) -> None:
    """Add every index generation in one folder, also one that is still being built."""
    try:
        entries = sorted(folder.iterdir())
    except FileNotFoundError, NotADirectoryError:
        return
    quarantined = folder.name == "quarantine"
    use.retired |= read_retired_vector_namespaces(folder)
    for entry in entries:
        semantic = entry.suffix == ".semantic"
        if not (semantic or entry.suffix == ".db" or (quarantined and ".db." in entry.name)):
            continue
        if entry.name.endswith(("-wal", "-shm")):
            continue
        database = entry.with_suffix(".db") if semantic else entry
        if database.resolve() == live:
            claim = (0, f"in service for {repository}")
        elif quarantined:
            claim = (4, f"the quarantined copy {entry} of {repository} refers to it. {_STEP}")
        elif (folder / f"{database.stem}{_GENERATION_PIN_SUFFIX}").exists():
            claim = (1, f"generation {database.stem} of {repository} is pinned")
        elif folder.name != "generations":
            claim = (2, f"the earlier index {database} of {repository} is still on disk. {_STEP}")
        else:
            claim = (2, f"generation {database.stem} of {repository} is still on disk")
        if semantic:
            found = use.namespaces
            # Not ``glob``, which skips folders it may not read.
            keys = {
                path.name for part in entry.iterdir() if part.is_dir() for path in part.iterdir()
            }
        else:
            found = use.names
            try:
                keys, listed = _linked_collections(entry)
            except sqlite3.Error as exc:
                # A quarantined copy may be damaged; it is out of service either way.
                if not quarantined:
                    use.problems.append(f"index {entry} cannot be read ({type(exc).__name__})")
                continue
            use.replaced.update(dict.fromkeys(listed, repository))
        for key in keys:
            found[key] = min(claim, found.get(key, claim))


def _local_use(registries: Tuple[str, ...]) -> _LocalUse:
    """Read every known registry and the generations of its repositories."""
    use = _LocalUse()
    resolver = SemanticNamespaceResolver()
    for registry in _registry_paths(registries):
        try:
            rows = json.loads(registry.read_text(encoding="utf-8")).items()
        except FileNotFoundError:
            use.problems.append(f"there is no repository registry at {registry}")
            continue
        except (OSError, ValueError, AttributeError) as exc:
            use.problems.append(f"registry {registry} cannot be read ({type(exc).__name__})")
            continue
        for repo_id, row in rows:
            try:
                name = str(row.get("name") or repo_id)
                index_path = Path(row["index_path"])
                use.repositories[resolver.derive_repo_hash(repo_id)] = name
                creator = vector_creator(row.get("registration_id"))
                if creator:
                    use.creators.add(creator)
                if not Path(row["path"]).exists():
                    use.problems.append(f"the folder of repository {name} is missing")
                elif not index_path.exists() and (
                    row.get("index_generation") or row.get("last_indexed_commit")
                ):
                    use.problems.append(f"the index of repository {name} is missing")
                roots = {index_path.parent, Path(row.get("index_location") or index_path.parent)}
                if index_path.parent.name == "generations":
                    roots.add(index_path.parent.parent)
                folders = {
                    (root / part).resolve()
                    for root in roots
                    for part in ("", "generations", "quarantine", "generations/quarantine")
                }
                for folder in sorted(folders):
                    _read_index_folder(use, folder, index_path.resolve(), name)
            except (OSError, KeyError, TypeError, AttributeError) as exc:
                use.problems.append(
                    f"repository {repo_id} in {registry} cannot be checked ({type(exc).__name__})"
                )
    try:
        for profile_id, profile in get_settings().get_semantic_profiles_config().items():
            for source in (profile, profile.get("build_metadata") or {}):
                if source.get("collection_name"):
                    use.names.setdefault(
                        str(source["collection_name"]),
                        (3, f"named by the semantic profile {profile_id}"),
                    )
    except Exception as exc:
        use.problems.append(f"the semantic profiles cannot be read ({type(exc).__name__})")
    return use


def _failure(exc: BaseException) -> str:
    """Name a failure without its text, which can hold the server address."""
    status = getattr(exc, "status_code", None)
    return type(exc).__name__ + (f", HTTP {status}" if isinstance(status, int) else "")


def _connect() -> Tuple[Any, str]:
    """Open the configured server; return the client and its address without credentials."""
    url = (os.environ.get("QDRANT_URL") or "").strip()
    server = os.environ.get("QDRANT_USE_SERVER", "true").lower() not in {"0", "false", "no"}
    if not server or not is_server_address(url):
        raise click.ClickException(
            "No Qdrant server is configured. Set QDRANT_URL to its http(s) address. Without a "
            "server, vectors are files inside the index folder and are removed with it."
        )
    try:
        from qdrant_client import QdrantClient

        client = QdrantClient(
            url=url, api_key=resolve_qdrant_server_api_key(), timeout=_TIMEOUT_SECONDS
        )
    except QdrantAuthConfigError as exc:
        raise click.ClickException(str(exc)) from None
    except Exception as exc:
        raise click.ClickException(f"Qdrant cannot be opened ({_failure(exc)})") from None
    return client, shown_address(url)


def _collection_names(client: Any) -> List[str]:
    return sorted(item.name for item in client.get_collections().collections)


def _vector_size(client: Any, name: str) -> str:
    try:
        vectors = client.get_collection(name).config.params.vectors
    except Exception:
        return "unreadable"
    if isinstance(vectors, dict):
        return ", ".join(f"{key}={value.size}" for key, value in sorted(vectors.items())) or "none"
    return str(getattr(vectors, "size", "none"))


def _count(client: Any, name: str) -> Optional[int]:
    try:
        return int(client.count(collection_name=name, exact=True).count)
    except Exception:
        return None


def _read_collections(client: Any, use: _LocalUse) -> Dict[str, _Collection]:
    try:
        names = _collection_names(client)
    except Exception as exc:
        raise click.ClickException(f"Qdrant did not list its collections ({_failure(exc)})")
    found = {}
    for name in names:
        size = _vector_size(client, name)
        found[name] = _Collection(name, _count(client, name), size, *use.classify(name))
    return found


def _total(found: Dict[str, _Collection]) -> str:
    known = sum(item.points or 0 for item in found.values())
    unread = sum(item.points is None for item in found.values())
    return f"{len(found)} collections, {known} points" + (
        f" ({unread} could not be counted)" if unread else ""
    )


def _show_problems(use: _LocalUse) -> None:
    for problem in dict.fromkeys(use.problems):
        click.echo(f"Not checked: {problem}", err=True)


_registry_option = click.option(
    "--registry",
    "registries",
    multiple=True,
    type=click.Path(dir_okay=False),
    help="Another repository registry on this machine whose indexes must be respected",
)


@click.group()
def collections() -> None:
    """List and delete vector collections on the Qdrant server."""


@collections.command("list")
@_registry_option
def list_collections(registries: Tuple[str, ...]) -> None:
    """Show every collection and why it is kept or could be deleted. Changes nothing."""
    client, address = _connect()
    with closing(client):
        use = _local_use(registries)
        found = _read_collections(client, use)
    click.echo(f"Qdrant server {address}: {_total(found)}")
    for status in (KEEP, CANDIDATE, UNKNOWN):
        for item in found.values():
            if item.status == status:
                click.echo("\n" + item.lines())
    click.echo("\n" + _SHARED_WARNING)
    _show_problems(use)


def _clear_deletion_lists(registries: Tuple[str, ...], gone: List[str]) -> None:
    """Drop what the live indexes still list for deletion in collections that are gone.

    Each new generation copies the list, so it would only grow. Rows are removed only now,
    because the server has just shown that their vectors are deleted. A failure is harmless.
    """
    from mcp_server.indexing.lock_registry import lock_registry

    marks = ",".join("?" * len(gone))
    for registry in _registry_paths(registries):
        try:
            rows = json.loads(registry.read_text(encoding="utf-8")).items()
        except OSError, ValueError:
            continue  # Readable a moment ago, so it is being replaced. The rows are harmless.
        for repo_id, row in rows:
            index = Path(row["index_path"])
            try:
                if not index.exists() or not _linked_collections(index)[1].intersection(gone):
                    continue
                with lock_registry.acquire(
                    repo_id, repo_path=Path(row["path"]), timeout=_LOCK_TIMEOUT_SECONDS
                ):
                    # A build may have published another index before the lock was free.
                    current = json.loads(registry.read_text(encoding="utf-8")).get(repo_id) or {}
                    if current.get("index_path") != row["index_path"]:
                        raise TimeoutError
                    uri = f"{index.resolve().as_uri()}?mode=rw"
                    with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
                        connection.execute(
                            f"DELETE FROM {_DELETION_LIST} WHERE collection IN ({marks})", gone
                        )
            except (OSError, ValueError, sqlite3.Error) as exc:
                click.echo(
                    f"The index of {row.get('name') or repo_id} still lists the deleted vectors "
                    f"({type(exc).__name__}). This wastes a little space and does no harm.",
                    err=True,
                )


def _refusal(item: _Collection, include_unknown: bool) -> Optional[str]:
    if item.status == KEEP:
        return f"{_printable(item.name)} is kept: {item.reason}"
    if item.status == UNKNOWN and not include_unknown:
        return (
            f"{_printable(item.name)} is unknown: {item.reason}. Add --include-unknown only if "
            "you know that nothing else uses it"
        )
    if item.points is None:
        return f"the points of {_printable(item.name)} cannot be counted"
    return None


def _changed_since_shown(
    client: Any, item: _Collection, registries: Tuple[str, ...], include_unknown: bool
) -> Optional[str]:
    """Check once more right before a deletion: a build may have started meanwhile."""
    use = _local_use(registries)
    if use.problems:
        return use.problems[0]
    size, points = _vector_size(client, item.name), _count(client, item.name)
    now = _Collection(item.name, points, size, *use.classify(item.name))
    if points != item.points:
        return f"{_printable(item.name)} no longer has {item.points} points"
    return _refusal(now, include_unknown)


@collections.command("delete")
@click.argument("names", nargs=-1, required=True)
@click.option("--yes", is_flag=True, help="Delete; without it the command only shows the plan")
@click.option(
    "--include-unknown",
    is_flag=True,
    help="Also delete named collections whose owner this machine cannot tell",
)
@_registry_option
def delete_collections(
    names: Tuple[str, ...], yes: bool, include_unknown: bool, registries: Tuple[str, ...]
) -> None:
    """Delete the collections with exactly these NAMES. Their vectors cannot be restored.

    Refuses everything if one name is missing, in use or unknown.
    """
    client, address = _connect()
    with closing(client):
        use = _local_use(registries)
        before = _read_collections(client, use)
        wanted = [*dict.fromkeys(names)]
        refusals = [
            (
                _refusal(before[name], include_unknown)
                if name in before
                else f"there is no collection named {_printable(name)} (patterns are not accepted)"
            )
            for name in wanted
        ]
        _show_problems(use)
        if use.problems:
            refusals.append(
                "not every index on this machine could be checked. Repair or unregister what is "
                "named above, or name the right registry with --registry"
            )
        if any(refusals):
            raise click.ClickException(
                "Nothing was deleted.\n" + "\n".join(f"- {text}" for text in refusals if text)
            )

        click.echo(f"Qdrant server {address}: {_total(before)}")
        click.echo(f"To delete, in this order ({len(wanted)}):")
        for name in wanted:
            click.echo("\n" + before[name].lines())
        click.echo("\n" + _SHARED_WARNING)
        if not yes:
            raise click.ClickException(
                "Nothing was deleted. Run the same command with --yes to delete these collections."
            )

        attempted: List[str] = []
        stopped = None
        for name in wanted:
            try:
                stopped = _changed_since_shown(client, before[name], registries, include_unknown)
                if stopped:
                    break
                attempted.append(name)
                if not client.delete_collection(name, timeout=_TIMEOUT_SECONDS):
                    stopped = f"the server did not confirm the deletion of {_printable(name)}"
                    break
            except (Exception, KeyboardInterrupt) as exc:
                stopped = f"{_printable(name)} failed ({_failure(exc)})"
                break

        click.echo("\nResult, read from the server again:")
        if stopped:
            click.echo(f"Stopped early: {stopped}")
        try:
            after = _read_collections(client, use)
        except click.ClickException as exc:
            tried = ", ".join(_printable(name) for name in attempted) or "none"
            raise click.ClickException(
                f"{exc.message}. The result is not known. Deletion was requested for: {tried}. "
                "Run `mcp-index repository collections list`."
            ) from None
    for name in wanted:
        points = after[name].points if name in after else None
        if name not in after:
            outcome = "deleted" if name in attempted else "gone, but not deleted by this command"
            outcome += f" ({before[name].points} points)"
        else:
            outcome = "still there" if name in attempted else "not attempted"
            outcome += f" ({'unreadable number of' if points is None else points} points)"
        click.echo(f"- {_printable(name)}: {outcome}")
    others = sorted(set(before) - set(after) - set(wanted))
    if others:
        click.echo("Also gone, but not by this command: " + ", ".join(map(_printable, others)))
    click.echo(f"Remaining: {_total(after)}")
    gone = [name for name in attempted if name not in after]
    if gone:
        _clear_deletion_lists(registries, gone)
    if stopped or any(name in after for name in wanted):
        raise click.ClickException("Not every named collection was deleted.")
