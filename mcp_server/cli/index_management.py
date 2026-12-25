"""
CLI commands for index management.

Provides convenient commands for managing SQLite and vector indexes.
"""

import errno
import json
import os
import shutil
import signal
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import click

# Add project root to path
project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))

from mcp_server.config.env_vars import (  # noqa: E402
    QdrantAuthConfigError,
    resolve_qdrant_server_api_key,
)
from mcp_server.config.settings import shown_address  # noqa: E402
from mcp_server.setup.semantic_preflight import run_semantic_preflight  # noqa: E402
from mcp_server.storage.sqlite_store import SQLiteStore  # noqa: E402

# Semantic vectors are owned by the generation-scoped SemanticIndexerRegistry
# (``ci__`` collections with provenance). The commands here build no standalone
# SemanticIndexer, so they neither read nor write a profile collection
# (Consiliency/Code-Index-MCP#142).
_SEMANTIC_REBUILD_POINTER = (
    "Build semantic vectors with `mcp-index repository sync --force-full` "
    "(register the checkout first with `mcp-index repository register <path>`)."
)
_LEGACY_SEMANTIC_REBUILD_REFUSAL = (
    "The legacy semantic (vector) rebuild is disabled: it wrote standalone profile "
    "collections that readiness and the generation-scoped semantic index cannot see. "
    + _SEMANTIC_REBUILD_POINTER
)
_REBUILD_REFUSAL = (
    "`mcp-index index rebuild` is disabled and changed nothing. Rebuild with "
    "`mcp-index repository sync --force-full` (register the checkout first with "
    "`mcp-index repository register <path>`). If the sync fails, fix the reported cause "
    "and run it again; search can be unavailable until a sync succeeds. Check the result "
    "with `mcp-index repository status`."
)
_SQLITE_INDEX = "code_index.db"
_INDEX_METADATA = ".index_metadata.json"
_LEGACY_VECTOR_DIR = "vector_index.qdrant"
_LEGACY_VECTOR_RESTORE_NOTE = (
    "Not restoring the legacy vector index: semantic vectors are generation-scoped. "
    + _SEMANTIC_REBUILD_POINTER
)
_VECTOR_COMPATIBILITY_NOTE = (
    "generation-scoped, not checked here (see `mcp-index repository status`)"
)


def _get_vector_backend_status() -> Dict[str, Any]:
    """Inspect active vector backend, preferring the live Qdrant server."""

    def _directory_size_mb(path: str) -> float:
        total_size = 0
        if os.path.exists(path):
            for dirpath, _, filenames in os.walk(path):
                for filename in filenames:
                    total_size += os.path.getsize(os.path.join(dirpath, filename))
        return total_size / (1024 * 1024)

    vector_path = os.getenv("QDRANT_PATH", _LEGACY_VECTOR_DIR)
    if os.path.exists(vector_path):
        # A file-backed store is the legacy standalone layout. Opening it with
        # QdrantClient takes (and can rewrite) its lock, so status reports it
        # from the filesystem only and never opens it (#142).
        return {
            "backend": "file",
            "location": vector_path,
            "collections": [],
            "size_mb": _directory_size_mb(vector_path),
            "legacy_read_only": True,
        }

    server_url = os.getenv("QDRANT_URL", "http://localhost:6333")
    if os.environ.get("QDRANT_USE_SERVER", "true").lower() == "true":
        # Resolved outside the broad except so a missing required key is reported.
        api_key = resolve_qdrant_server_api_key()
        try:
            from qdrant_client import QdrantClient

            client = QdrantClient(url=server_url, api_key=api_key, timeout=5)
            collection_descriptions = list(client.get_collections().collections)
            details = []
            for collection_meta in collection_descriptions:
                info = client.get_collection(collection_meta.name)
                vectors = info.config.params.vectors
                size = getattr(vectors, "size", None)
                points = getattr(info, "points_count", None)
                details.append(
                    {
                        "name": collection_meta.name,
                        "size": size,
                        "points": points,
                    }
                )
            storage_hint = "qdrant_storage"
            return {
                "backend": "server",
                "location": shown_address(server_url),
                "collections": details,
                "size_mb": _directory_size_mb(storage_hint),
            }
        except Exception:
            pass

    return {}


def _copy_owner_writable(source: str, target: str) -> None:
    """Copy a file with its permissions, so a private backup stays private.

    Owner write is added because a read-only backup must not give a read-only index.
    """
    shutil.copyfile(source, target)
    os.chmod(target, stat.S_IMODE(os.stat(source).st_mode) | stat.S_IWUSR)


def _file_states(paths: List[str]) -> List[Optional[Tuple[int, int, int]]]:
    """Identity, size and mtime of each file; None for a missing one."""
    states: List[Optional[Tuple[int, int, int]]] = []
    for path in paths:
        try:
            info = os.stat(path)
            states.append((info.st_ino, info.st_size, info.st_mtime_ns))
        except FileNotFoundError:
            states.append(None)
    return states


def _verify_staged_index(path: str) -> None:
    """Recover the staged copy, require a readable index and leave it in WAL mode."""
    with closing(sqlite3.connect(path)) as conn:
        # Rolls back a copied journal, or folds a copied WAL into the file.
        mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        if mode != "delete":
            raise click.ClickException(f"its journal cannot be folded (mode {mode})")
        problem = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        if problem != "ok":
            raise click.ClickException(f"it is damaged ({problem})")
        # The same two layouts SQLiteStore opens.
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "bm25_content" not in tables and not tables.issuperset(
            {"schema_version", "repositories", "files", "symbols"}
        ):
            raise click.ClickException("it is not a code index")
        # SQLiteStore sets WAL only when it is created, so a running server would
        # otherwise keep using the new index in rollback-journal mode.
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode != "wal":
            raise click.ClickException(f"it cannot be switched to WAL mode (mode {mode})")


@contextmanager
def _locked_for_replacement(target: str) -> Iterator[None]:
    """Hold ``target`` exclusively, folded into one file, while it is replaced.

    A leftover journal would be replayed into the new database, so none may remain.
    Any open read or write is refused. An idle server is not always detected.
    """
    if not os.path.exists(target):
        open(target, "ab").close()  # So that a server starting now is locked out too.
    if not os.access(target, os.W_OK):
        # SQLite would silently take no lock on a read-only file.
        raise click.ClickException(f"{target} is read-only")
    before = os.stat(target)
    with closing(sqlite3.connect(target, isolation_level=None)) as conn:
        try:
            conn.execute("PRAGMA journal_mode=DELETE").fetchall()
            conn.execute("BEGIN EXCLUSIVE")
            # Asked under the lock: another process may have switched back to WAL.
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if mode != "delete":
                raise sqlite3.OperationalError(f"journal mode is still {mode}")
        except sqlite3.OperationalError as e:
            raise click.ClickException(
                f"another process has {target} open, or it cannot be prepared ({e}). "
                "Stop any server first; an idle one is not always detected"
            ) from e
        except sqlite3.DatabaseError:
            # Not a readable database, so its journals hold nothing usable. Closed
            # now, because closing later could touch the new database's journals.
            conn.close()
        if not os.path.samestat(before, os.stat(target)):
            raise click.ClickException(f"another process just replaced {target}; run this again")
        for suffix in ("-wal", "-shm", "-journal"):
            if os.path.exists(target + suffix):
                os.remove(target + suffix)
        if os.name == "nt":
            conn.close()  # Windows cannot rename over an open file.
        yield


def _transfer_index(source_dir: str, target_dir: str, *, done: str, failed: str) -> bool:
    """Replace the index and metadata in ``target_dir`` with verified copies.

    Everything is prepared in a private folder beside the target. The old index
    stays complete until one rename puts the new one in its place. Returns
    whether the source had metadata.
    """
    # Resolved, because SQLite keeps the journals beside the real file.
    source = os.path.realpath(os.path.join(source_dir, _SQLITE_INDEX))
    target = os.path.join(target_dir, _SQLITE_INDEX)
    target_metadata = os.path.join(target_dir, _INDEX_METADATA)
    metadata_problem = None
    try:
        if not os.path.isfile(source):
            raise click.ClickException(f"{source_dir} contains no {_SQLITE_INDEX}")
        if os.path.exists(target) and os.path.samefile(source, target):
            raise click.ClickException("the backup and the current index are the same file")

        with tempfile.TemporaryDirectory(
            prefix=".index-staging-", dir=target_dir, ignore_cleanup_errors=True
        ) as staging:
            staged = os.path.join(staging, _SQLITE_INDEX)
            staged_metadata = os.path.join(staging, _INDEX_METADATA)
            sources = [source, source + "-wal", source + "-journal"]
            sources.append(os.path.join(source_dir, _INDEX_METADATA))
            copies = [staged, staged + "-wal", staged + "-journal", staged_metadata]
            states = _file_states(sources)
            for path, copy, state in zip(sources, copies, states):
                if state is not None:
                    _copy_owner_writable(path, copy)
            if _file_states(sources) != states:
                raise click.ClickException(
                    "the index changed while it was copied. Stop any server first and retry"
                )
            has_metadata = states[-1] is not None
            _verify_staged_index(staged)
            for path in [staged, staged_metadata] if has_metadata else [staged]:
                with open(path, "rb+") as handle:
                    os.fsync(handle.fileno())

            with _locked_for_replacement(target):
                os.replace(staged, target)
            try:
                if has_metadata:
                    os.replace(staged_metadata, target_metadata)
                elif os.path.exists(target_metadata):
                    os.remove(target_metadata)  # It described the replaced index.
            except OSError as e:
                metadata_problem = e
            if os.name != "nt":
                # Best effort: both renames are already in effect.
                with suppress(OSError):
                    directory = os.open(target_dir, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
    except (click.ClickException, OSError, sqlite3.Error) as e:
        detail = e.message if isinstance(e, click.ClickException) else e
        raise click.ClickException(f"{failed}: {detail}") from e

    if metadata_problem is not None:
        raise click.ClickException(
            f"The index was {done}, but its metadata was not: {metadata_problem}. "
            f"{target_metadata} may still describe the replaced index."
        )
    return has_metadata


@contextmanager
def _cleanup_on_sigterm() -> Iterator[None]:
    """Exit normally on SIGTERM, so that temporary folders are removed."""

    def _exit(*_args: Any) -> None:
        sys.exit(128 + signal.SIGTERM)

    previous = signal.signal(signal.SIGTERM, _exit)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous or signal.SIG_DFL)


def _folder_for_checked_copy(size: int) -> str:
    """The usual temporary folder, or the index's own if that one is too small."""
    for folder in (tempfile.gettempdir(), os.curdir):
        if os.access(folder, os.W_OK) and shutil.disk_usage(folder).free >= size:
            return folder
    raise click.ClickException(
        f"Cannot back up the current index: no room for a temporary copy of {size:,} bytes. "
        "Set TMPDIR to a folder with more free space"
    )


def _write_synced(source: str, target: str) -> None:
    """Copy plain bytes and permissions, and sync through the writing handle."""
    with open(source, "rb") as reader, open(target, "xb") as writer:
        shutil.copyfileobj(reader, writer, 1024 * 1024)
        writer.flush()
        try:
            os.fsync(writer.fileno())
        except OSError as e:
            # Some mounts cannot sync. A failed write (EIO, ENOSPC) must still stop.
            if e.errno not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
                raise
    os.chmod(target, stat.S_IMODE(os.stat(source).st_mode))


def _write_backup(backup_dir: str) -> bool:
    """Check a local copy of the current index, then write it to ``backup_dir``.

    SQLite never opens a file in ``backup_dir``: it may be a network mount without
    file locks or shared memory. Returns whether there was metadata.
    """
    failed = f"Cannot back up to {backup_dir}"
    source = os.path.realpath(_SQLITE_INDEX)
    target = os.path.join(backup_dir, _SQLITE_INDEX)
    target_metadata = os.path.join(backup_dir, _INDEX_METADATA)
    metadata_problem = None
    try:
        os.makedirs(backup_dir, exist_ok=True)
        if os.path.exists(target):
            if os.path.samefile(source, target):
                raise click.ClickException(f"{failed}: it holds the current index itself")
            if not os.access(target, os.W_OK):
                raise click.ClickException(f"{failed}: the earlier backup there is read-only")

        database, *others = [
            state[1] if state else 0
            for state in _file_states(
                [source, source + "-wal", source + "-journal", _INDEX_METADATA]
            )
        ]
        # Folding a journal can grow the database by about the journal's size.
        parent = _folder_for_checked_copy(database + 2 * sum(others))
        # Private (0700), because an index holds source text.
        with (
            _cleanup_on_sigterm(),
            tempfile.TemporaryDirectory(
                prefix="mcp-index-backup-", dir=parent, ignore_cleanup_errors=True
            ) as checked,
            tempfile.TemporaryDirectory(
                prefix=".index-staging-", dir=backup_dir, ignore_cleanup_errors=True
            ) as staging,
        ):
            has_metadata = _transfer_index(
                os.curdir, checked, done="copied", failed="Cannot back up the current index"
            )
            names = [_SQLITE_INDEX, _INDEX_METADATA] if has_metadata else [_SQLITE_INDEX]
            for name in names:
                _write_synced(os.path.join(checked, name), os.path.join(staging, name))

            for suffix in ("-wal", "-journal"):
                # SQLite would replay it into the new backup.
                if os.path.exists(target + suffix) and os.path.getsize(target + suffix):
                    raise click.ClickException(
                        f"{failed}: it holds {_SQLITE_INDEX}{suffix} from an earlier index. "
                        "Use a new folder"
                    )
            os.replace(os.path.join(staging, _SQLITE_INDEX), target)
            try:
                if has_metadata:
                    os.replace(os.path.join(staging, _INDEX_METADATA), target_metadata)
                elif os.path.exists(target_metadata):
                    os.remove(target_metadata)  # It described the earlier backup.
            except OSError as e:
                metadata_problem = e
    except OSError as e:
        raise click.ClickException(f"{failed}: {e}") from e

    if os.path.exists(checked):
        click.echo(f"⚠️ Could not remove the temporary copy in {checked}", err=True)
    if metadata_problem is not None:
        raise click.ClickException(
            f"The index was backed up, but its metadata was not: {metadata_problem}. "
            f"{target_metadata} may still describe the earlier backup."
        )
    return has_metadata


@click.group()
def index():
    """Index management commands."""


@index.command()
@click.option("--detailed", "-d", is_flag=True, help="Show detailed compatibility information")
def check_compatibility(detailed: bool):
    """Check if current configuration is compatible with existing indexes."""
    try:
        # Check SQLite index
        sqlite_exists = os.path.exists("code_index.db")
        sqlite_compatible = True
        symbol_count = 0

        if sqlite_exists:
            try:
                store = SQLiteStore("code_index.db")
                with store._get_connection() as conn:
                    cursor = conn.execute("SELECT COUNT(*) FROM symbols")
                    symbol_count = cursor.fetchone()[0]
            except Exception as e:
                sqlite_compatible = False
                if detailed:
                    click.echo(f"SQLite error: {e}", err=True)

        # Check metadata
        metadata_exists = os.path.exists(".index_metadata.json")
        metadata = {}
        if metadata_exists:
            try:
                with open(".index_metadata.json", "r") as f:
                    metadata = json.load(f)
            except Exception as e:
                if detailed:
                    click.echo(f"Metadata error: {e}", err=True)

        # Display results
        click.echo("Index Compatibility Status:")
        click.echo(f"  SQLite index: {'✅ Compatible' if sqlite_compatible else '❌ Incompatible'}")
        click.echo(f"  Vector index: ℹ️ {_VECTOR_COMPATIBILITY_NOTE}")
        click.echo(f"  Metadata: {'✅ Present' if metadata_exists else '❌ Missing'}")

        if sqlite_exists:
            click.echo(f"  Symbol count: {symbol_count:,}")

        if detailed and metadata:
            click.echo("\nMetadata details:")
            click.echo(f"  Embedding model: {metadata.get('embedding_model', 'unknown')}")
            click.echo(f"  Created: {metadata.get('created_at', 'unknown')}")
            click.echo(f"  Git commit: {metadata.get('git_commit', 'unknown')}")

        # Vector indexes are generation-scoped and attested by repository
        # readiness, so the verdict here covers SQLite and metadata only.
        overall_compatible = sqlite_compatible and metadata_exists
        click.echo(f"\nOverall: {'✅ All compatible' if overall_compatible else '❌ Issues found'}")

        sys.exit(0 if overall_compatible else 1)

    except Exception as e:
        click.echo(f"Error checking compatibility: {e}", err=True)
        sys.exit(1)


@index.command()
@click.option("--force", "-f", is_flag=True, help="Accepted for compatibility; has no effect")
@click.option("--sqlite-only", is_flag=True, help="Accepted for compatibility; has no effect")
@click.option("--vector-only", is_flag=True, help="Accepted for compatibility; has no effect")
@click.option(
    "--semantic-profile",
    "semantic_profiles",
    multiple=True,
    help="Accepted for compatibility; has no effect",
)
@click.option("--sample-size", default=0, help="Accepted for compatibility; has no effect")
def rebuild(
    force: bool,
    sqlite_only: bool,
    vector_only: bool,
    semantic_profiles: tuple[str, ...],
    sample_size: int,
):
    """Disabled: use `mcp-index repository sync --force-full`."""
    if vector_only or semantic_profiles:
        raise click.ClickException(_LEGACY_SEMANTIC_REBUILD_REFUSAL)
    raise click.ClickException(_REBUILD_REFUSAL)


@index.command()
def status():
    """Show current index status."""
    click.echo("Index Status Report")
    click.echo("=" * 30)
    click.echo(
        "Local runtime index state is restored/generated on disk for MCP use; the shared baseline is published via GitHub artifacts, not normal git history."
    )

    # SQLite index
    sqlite_path = "code_index.db"
    if os.path.exists(sqlite_path):
        try:
            store = SQLiteStore(sqlite_path)
            with store._get_connection() as conn:
                # Get symbol count
                cursor = conn.execute("SELECT COUNT(*) FROM symbols")
                symbol_count = cursor.fetchone()[0]

                # Get file count
                cursor = conn.execute("SELECT COUNT(*) FROM files")
                file_count = cursor.fetchone()[0]

                # Get database size
                db_size = os.path.getsize(sqlite_path) / (1024 * 1024)  # MB

                cursor = conn.execute("SELECT COUNT(*) FROM fts_code")
                lexical_count = cursor.fetchone()[0]

                click.echo("SQLite Index:")
                click.echo(f"  📁 Files indexed: {file_count:,}")
                click.echo(f"  🔍 Symbols found: {symbol_count:,}")
                click.echo(f"  📝 Lexical rows: {lexical_count:,}")
                click.echo(f"  💾 Database size: {db_size:.1f} MB")

        except Exception as e:
            click.echo(f"SQLite Index: ❌ Error reading ({e})")
    else:
        click.echo("SQLite Index: ❌ Not found")

    # Vector index
    vector_problem = None
    try:
        vector_status = _get_vector_backend_status()
    except QdrantAuthConfigError as e:
        # Normal for a lexical-only setup, so report it and finish the report.
        vector_status, vector_problem = {}, e
    if vector_problem is not None:
        click.echo(f"Vector Index: ⚠️ Not checked ({vector_problem})")
    elif vector_status:
        try:
            click.echo("Vector Index:")
            click.echo(f"  🔌 Backend: {vector_status['backend']} ({vector_status['location']})")
            click.echo(f"  💾 Storage size: {vector_status['size_mb']:.1f} MB")
            collections = vector_status.get("collections") or []
            if collections:
                click.echo(f"  🧠 Collections: {len(collections)}")
                for collection in collections:
                    click.echo(
                        f"     - {collection['name']}"
                        + (
                            f" ({collection['points']} pts, dim={collection['size']})"
                            if collection.get("size")
                            else ""
                        )
                    )
            elif vector_status.get("legacy_read_only"):
                click.echo(
                    "  ⚠️ Legacy file-backed store: not opened (read-only report). "
                    "Semantic vectors are generation-scoped; see `mcp-index repository status`."
                )
            elif vector_status["backend"] == "file":
                click.echo("  ⚠️ Could not read collection info")

        except Exception as e:
            click.echo(f"Vector Index: ❌ Error reading ({e})")
    else:
        click.echo("Vector Index: ❌ Not found (optional - requires semantic deps)")

    # Metadata
    metadata_path = ".index_metadata.json"
    if os.path.exists(metadata_path):
        try:
            with open(metadata_path, "r") as f:
                metadata = json.load(f)

            click.echo("Metadata:")
            click.echo(f"  🤖 Embedding model: {metadata.get('embedding_model', 'unknown')}")
            click.echo(f"  📅 Created: {metadata.get('created_at', 'unknown')}")
            click.echo(f"  🔗 Git commit: {metadata.get('git_commit', 'unknown')[:8]}...")
            semantic_profiles = metadata.get("semantic_profiles") or {}
            if isinstance(semantic_profiles, dict) and semantic_profiles:
                click.echo("  🧩 Semantic profiles: " + ", ".join(sorted(semantic_profiles.keys())))
                for profile_id in sorted(semantic_profiles.keys()):
                    profile_meta = semantic_profiles.get(profile_id) or {}
                    collection = profile_meta.get("collection_name", "unknown")
                    model = profile_meta.get("embedding_model", "unknown")
                    click.echo(f"     - {profile_id}: {model} @ {collection}")

        except Exception as e:
            click.echo(f"Metadata: ❌ Error reading ({e})")
    else:
        click.echo("Metadata: ❌ Not found")


@index.command()
@click.argument("backup_dir")
def backup(backup_dir: str):
    """Create backup of current indexes.

    An earlier backup in the same folder is replaced only by a verified copy.
    """
    from datetime import datetime

    if not backup_dir:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = f"index_backup_{timestamp}"

    if not os.path.isfile(_SQLITE_INDEX):
        raise click.ClickException(f"No index to back up: {_SQLITE_INDEX} not found")

    has_metadata = _write_backup(backup_dir)
    click.echo("📦 Backed up SQLite index")
    if has_metadata:
        click.echo("📦 Backed up metadata")

    # The legacy vector directory is not backed up: restore never brings it
    # back, and semantic vectors are generation-scoped (#142).
    if os.path.exists(_LEGACY_VECTOR_DIR):
        click.echo("⚠️ Skipping legacy vector index (generation-scoped vectors are not backed up)")

    click.echo(f"✅ Backup completed: {backup_dir} ({2 if has_metadata else 1} items)")


@index.command()
@click.argument("backup_dir")
def restore(backup_dir: str):
    """Restore indexes from backup.

    The current index is replaced only after a copy of the backup has been verified.
    Stop any server first; an idle one is not always detected.
    """
    if not os.path.isdir(backup_dir):
        raise click.ClickException(f"Backup directory not found: {backup_dir}")

    click.echo(f"Restoring from backup: {backup_dir}")
    has_metadata = _transfer_index(
        backup_dir, os.curdir, done="restored", failed=f"Cannot restore from {backup_dir}"
    )
    click.echo("♻️ Restored SQLite index")
    if has_metadata:
        click.echo("♻️ Restored metadata")
    else:
        click.echo("ℹ️ The backup has no metadata, so none is kept for the replaced index")

    # The legacy vector directory is neither removed nor recreated: semantic
    # vectors are generation-scoped and rebuilt by repository sync (#142).
    if os.path.exists(os.path.join(backup_dir, _LEGACY_VECTOR_DIR)):
        click.echo(f"⚠️ {_LEGACY_VECTOR_RESTORE_NOTE}")

    click.echo(f"✅ Restore completed ({2 if has_metadata else 1} items)")


@index.command()
def check_semantic():
    """Check semantic search configuration and status."""
    from mcp_server.config.settings import reload_settings

    settings = reload_settings()
    report = run_semantic_preflight(
        settings=settings,
        profile=settings.get_semantic_default_profile(),
        strict=settings.semantic_strict_mode,
    )

    click.echo("Semantic Search Configuration Check")
    click.echo("=" * 40)
    click.echo(f"Overall ready: {'✅' if report.overall_ready else '❌'}")
    click.echo(
        "Can write semantic vectors: " + ("✅" if report.can_write_semantic_vectors else "❌")
    )
    click.echo(f"Profiles: {report.profiles.status.value} - {report.profiles.message}")
    click.echo(f"Enrichment: {report.enrichment.status.value} - {report.enrichment.message}")
    click.echo(f"Embedding: {report.embedding.status.value} - {report.embedding.message}")
    click.echo(f"Qdrant: {report.qdrant.status.value} - {report.qdrant.message}")
    click.echo(f"Collection: {report.collection.status.value} - {report.collection.message}")

    if report.warnings:
        click.echo("\nWarnings:")
        for warning in report.warnings:
            click.echo(f"- {warning}")

    if report.blocker is not None:
        click.echo("\nSemantic write blocker:")
        click.echo(f"  Code: {report.blocker.code}")
        click.echo(f"  Reason: {report.blocker.message}")
        if report.blocker.remediation:
            click.echo("  Remediation:")
            for fix in report.blocker.remediation:
                click.echo(f"  - {fix}")

    click.echo("\nEffective config:")
    click.echo(json.dumps(report.to_dict()["effective_config"], indent=2))

    if report.strict_mode and not report.can_write_semantic_vectors:
        raise click.ClickException("Strict semantic preflight failed")


if __name__ == "__main__":
    index()
