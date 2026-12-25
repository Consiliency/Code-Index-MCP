import asyncio
import logging
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, List, Optional

from watchdog.events import (
    FileDeletedEvent,
    FileModifiedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)

from ..config.index_config import skip_disabled_repository
from ..core.ignore_patterns import build_walker_filter
from ..core.path_resolver import PathResolver
from ..core.repo_context import RepoContext
from ..dispatcher.dispatcher_enhanced import EnhancedDispatcher
from ..indexing.lock_registry import WriterWaitCancelled, lock_registry
from ..plugins.language_registry import get_all_extensions
from .event_queue import BoundedObserver, ChangeBuffer, Changes, event_paths
from .sweeper import SYNCED_ACTIONS, sync_needs_retry

if TYPE_CHECKING:
    from ..storage.git_index_manager import GitAwareIndexManager

logger = logging.getLogger(__name__)

# Directory names whose contents we never want to reindex. Matching is done
# against the path parts, so a nested ".git/objects/…" is skipped just as
# reliably as a top-level ".git/…".
_EXCLUDED_DIR_PARTS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mcp-index",
        ".indexes",
        ".tox",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",  # rust
        ".gradle",
        ".idea",
        ".vscode",
        "coverage",
        "htmlcov",
    }
)


def _is_excluded(path: Path) -> bool:
    """Return True when `path` lies under a directory we should ignore."""
    try:
        parts = path.parts
    except Exception:
        return True
    return any(part in _EXCLUDED_DIR_PARTS for part in parts)


def _swallow_task_exception(task: asyncio.Task) -> None:
    """Surface asyncio.create_task failures instead of silently dropping them."""
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    except Exception:
        return
    if exc is not None:
        logger.error("Background cache-invalidation task failed (%s)", type(exc).__name__)


class _Handler(FileSystemEventHandler):
    """Watchdog handler with a debounced, bounded backlog.

    File events collect in order, one per path, and are applied together after
    a quiet window. This prevents rebase/checkout/merge storms from generating
    thousands of dispatcher calls. When more paths change than the backlog
    holds, the worker rescans instead (#160).
    """

    DEBOUNCE_SECONDS = 0.5
    # Continuous churn must not postpone the backlog forever.
    MAX_DELAY_SECONDS = 2.0
    DRAIN_TICK_SECONDS = 0.1
    # First wait before a failed batch is tried again; doubles up to the limit.
    RETRY_SECONDS = 30.0
    MAX_RETRY_SECONDS = 3600.0

    def __init__(
        self,
        dispatcher: EnhancedDispatcher,
        query_cache=None,
        path_resolver: Optional[PathResolver] = None,
        ctx: Optional[RepoContext] = None,
        index_manager: Optional["GitAwareIndexManager"] = None,
    ):
        self.dispatcher = dispatcher
        self.index_manager = index_manager
        self.query_cache = query_cache
        self.path_resolver = path_resolver or PathResolver()
        workspace_root = getattr(self.path_resolver, "repository_root", None) or Path.cwd()
        self.ctx = ctx or RepoContext(
            repo_id=str(Path(workspace_root).resolve()),
            sqlite_store=getattr(dispatcher, "sqlite_store", None),
            workspace_root=Path(workspace_root),
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                repository_id=str(Path(workspace_root).resolve()),
                path=Path(workspace_root),
                tracked_branch="main",
                name=Path(workspace_root).name,
            ),
        )
        self.code_extensions = get_all_extensions()

        self._pending = ChangeBuffer()
        self._first_pending_at = 0.0
        self._last_pending_at = 0.0
        self._retry_at: Optional[float] = None
        self._retry_delay = self.RETRY_SECONDS
        # A batch was lost or failed, so the next sync may change any file.
        self._any_file_changed = False
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker = threading.Thread(
            target=self._drain_loop, daemon=True, name="mcp-watcher-debounce"
        )
        self._worker.start()

    # ------------------------------------------------------------------
    # Debounce queue

    def _note_pending(self) -> None:
        """Restart the quiet window. The caller holds the lock and adds next."""
        now = time.monotonic()
        if not len(self._pending):
            self._first_pending_at = now
        self._last_pending_at = now

    def _retry_later(self) -> None:
        """Repeat a failed batch as one rescan. New events are still handled at once."""
        self._any_file_changed = True
        self._retry_at = time.monotonic() + self._retry_delay
        self._retry_delay = min(self._retry_delay * 2, self.MAX_RETRY_SECONDS)

    def _recovered(self) -> None:
        self._retry_at = None
        self._retry_delay = self.RETRY_SECONDS

    def _take_due(self) -> Optional[Changes]:
        """The backlog once it is due, or an empty batch when a retry is."""
        now = time.monotonic()
        with self._lock:
            if not len(self._pending) or (
                now < self._last_pending_at + self.DEBOUNCE_SECONDS
                and now < self._first_pending_at + self.MAX_DELAY_SECONDS
            ):
                if self._retry_at is None or now < self._retry_at:
                    return None
                self._retry_at = None
                return Changes([])
            return self._pending.take()

    def _drain_loop(self) -> None:
        # Stopping must not wait out another process's build.
        with lock_registry.waits_end_with(self._stop_event):
            while not self._stop_event.is_set():
                changes = self._take_due()
                if changes is not None:
                    self._apply_changes(changes, lambda: not self._stop_event.is_set())
                self._stop_event.wait(self.DRAIN_TICK_SECONDS)

    def _apply_changes(self, changes: Changes, keep_running: Callable[[], bool]) -> None:
        if changes.shed:
            self._any_file_changed = True
        try:
            if self._is_managed():
                if not changes.events and not changes.shed and self._is_fenced():
                    # A sync now would wait for a build or start a full one.
                    self._retry_later()
                    return
                # Git decides what is indexed, so one reconciliation covers
                # every event, including any that were discarded.
                self._reconcile_if_managed(
                    *(path for event in changes.events for path in event_paths(event))
                )
                return
            if not changes.events:
                self._rescan(keep_running)
                self._recovered()
                return
            # An ignore file that cannot be used fails the batch before it changes a row.
            root = Path(self.ctx.workspace_root).absolute()
            rules = build_walker_filter(root)
            paths = {path for event in changes.events for path in event_paths(event)}
            # The rules cover the root only.
            ignored = {p for p in paths if p.absolute().is_relative_to(root) and rules(p)}
        except WriterWaitCancelled:
            return  # The watch ended, or the process is shutting down.
        except Exception as exc:
            logger.error("watcher drain failed (%s)", type(exc).__name__)
            self._retry_later()
            return
        for event in changes.events:
            if not keep_running():
                return
            path = Path(str(event.src_path))
            try:
                if event.event_type == "moved":
                    dest = Path(str(event.dest_path))
                    if not {path, dest} & ignored:
                        self._handle_file_move(path, dest)
                        continue
                    # Without the other end it is a plain removal or addition.
                    self._remove_file_from_index(path)
                    path = dest
                if event.event_type == "deleted" or path in ignored:
                    self._remove_file_from_index(path)
                else:
                    self._trigger_reindex(path)
            except Exception as exc:
                logger.error(
                    "watcher drain failed for %s (action=%s, error=%s)",
                    path,
                    event.event_type,
                    type(exc).__name__,
                )

    def _rescan(self, keep_running: Callable[[], bool]) -> None:
        """Rebuild the direct-mutation view after events were discarded.

        Indexes every eligible file on disk, then removes rows whose file is
        gone, which covers any lost creates, edits, moves and deletes. Ignored
        files and links are skipped, because the lost events may not concern them.
        """
        root = self.ctx.workspace_root
        logger.warning("Watcher rescanning %s because events were discarded", root)
        ignored = build_walker_filter(root)
        errors: List[OSError] = []
        for directory, children, names in os.walk(root, onerror=errors.append, followlinks=False):
            children[:] = [name for name in children if not ignored(Path(directory) / name)]
            for name in names:
                if not keep_running():
                    return
                path = Path(directory) / name
                if self._is_indexable(path) and not path.is_symlink() and not ignored(path):
                    try:
                        self._trigger_reindex(path)
                    except Exception as exc:
                        logger.error("rescan failed for %s (%s)", path, type(exc).__name__)
        # A folder deleted during the walk took its files with it. One that cannot
        # be read, or a missing root, says nothing about which files are gone.
        unreadable = [
            error
            for error in errors
            if not isinstance(error, (FileNotFoundError, NotADirectoryError)) or not root.is_dir()
        ]
        if unreadable:
            logger.warning(
                "Watcher could not read %d folder(s); keeping every indexed row", len(unreadable)
            )
            return
        try:
            store = self.ctx.sqlite_store
            indexed = [
                root / record["relative_path"]
                for record in store.get_all_files(store.get_repository(str(root))["id"])
            ]
        except Exception as exc:
            logger.warning(
                "Cannot list indexed files (%s); rows of files deleted while events were "
                "discarded stay until the next reindex",
                type(exc).__name__,
            )
            return
        for path in indexed:
            if not keep_running():
                return
            if not path.exists():
                self._remove_file_from_index(path)

    def stop(self) -> None:
        """Stop the debounce worker. Idempotent."""
        self._stop_event.set()
        self._worker.join()

    def flush(self) -> None:
        """Force-drain all pending events immediately. For use in tests only."""
        with self._lock:
            changes = self._pending.take()
        if changes.events or changes.shed:
            self._apply_changes(changes, lambda: True)

    # ------------------------------------------------------------------
    # Dispatcher-side actions (run on the worker thread)

    async def _invalidate_cache_for_file(self, path: Optional[Path]) -> None:
        if not self.query_cache:
            return
        try:
            if path is None:
                await self.query_cache.clear_all()
                return
            count = await self.query_cache.invalidate_file_queries(str(path))
            if count > 0:
                logger.debug("Invalidated %d cache entries for %s", count, path)
        except Exception as exc:
            logger.error("Cache invalidation failed for %s (%s)", path, type(exc).__name__)

    def _kick_cache_invalidation(self, path: Optional[Path]) -> None:
        """Drop the cached results of one file, or all of them for ``None``."""
        if not self.query_cache:
            return
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = None
        try:
            if loop is not None and loop.is_running():
                task = asyncio.ensure_future(self._invalidate_cache_for_file(path), loop=loop)
                task.add_done_callback(_swallow_task_exception)
            else:
                asyncio.run(self._invalidate_cache_for_file(path))
        except Exception as exc:
            logger.error(
                "Failed to schedule cache invalidation for %s (%s)", path, type(exc).__name__
            )

    def _is_managed(self) -> bool:
        return isinstance(self.dispatcher, EnhancedDispatcher)

    def _registered(self) -> Optional[Any]:
        """The registry entry this handler was started for, unless it is gone."""
        if self.index_manager is None or not self.ctx.workspace_root.is_dir():
            return None
        repo = self.index_manager.registry.get_repository(self.ctx.repo_id)
        owner = getattr(self.ctx.registry_entry, "registration_id", None)
        return repo if repo is not None and repo.registration_id == owner else None

    def _is_fenced(self) -> bool:
        repo = self._registered()
        return repo is not None and bool(repo.staleness_reason)

    def _reconcile_if_managed(self, *paths: Path) -> bool:
        """Sync a managed repository. No paths means the changed files are unknown."""
        if not self._is_managed():
            return False
        if self.index_manager is None:
            logger.warning("Watcher mutation unavailable without a generation owner")
            return True
        ctx = self.index_manager._resolve_ctx(self.ctx.repo_id)
        if ctx is None:
            logger.warning("Watcher reconciliation requires a registered repository context")
            # Also the answer when Git could not be read just now.
            if self._registered() is not None:
                self._retry_later()
            return True
        owner = self.ctx.registry_entry
        if (
            getattr(owner, "registration_id", None) is None
            or ctx.registry_entry.registration_id != owner.registration_id
            or ctx.workspace_root.resolve() != self.ctx.workspace_root.resolve()
        ):
            logger.warning("Watcher reconciliation owner changed")
            return True
        self.ctx = ctx
        if skip_disabled_repository(ctx.workspace_root):
            # Not a failure; an earlier one needs no retry either.
            self._recovered()
            return True
        result = self.index_manager.sync_repository_index(
            ctx.repo_id,
            expected_registration_id=owner.registration_id,
            require_auto_sync=True,
        )
        if result.action in SYNCED_ACTIONS:
            self._recovered()
        elif sync_needs_retry(result) or (
            # A refusal does not make up for an earlier failure.
            self._retry_at is None
            and self._retry_delay > self.RETRY_SECONDS
        ):
            self._retry_later()
        if self._any_file_changed and result.action in SYNCED_ACTIONS:
            self._any_file_changed = False
            self._kick_cache_invalidation(None)
        elif result.action in {"full_index", "incremental_update"}:
            for path in paths or (None,):
                self._kick_cache_invalidation(path)
        return True

    def _trigger_reindex(self, path: Path) -> None:
        if self._reconcile_if_managed(path):
            return
        if path.suffix not in self.code_extensions:
            return
        if not path.exists():
            return
        logger.info("Re-indexing %s", path)
        if self.ctx is None:
            return
        guarded_index = getattr(type(self.dispatcher), "index_file_guarded", None)
        if guarded_index is not None:
            observed_hash = self.path_resolver.compute_content_hash(path)
            self.dispatcher.remove_file(self.ctx, path)
            self.dispatcher.index_file_guarded(self.ctx, path, observed_hash)
        else:
            self.dispatcher.remove_file(path)
            self.dispatcher.index_file(path)
        self._kick_cache_invalidation(path)

    def trigger_reindex(self, path: Path) -> None:
        """Public test/integration entrypoint — skips the existence check."""
        if self._reconcile_if_managed(path):
            return
        if path.suffix not in self.code_extensions:
            return
        logger.info("Re-indexing %s", path)
        if self.ctx is None:
            return
        try:
            guarded_index = getattr(type(self.dispatcher), "index_file_guarded", None)
            if guarded_index is not None:
                observed_hash = self.path_resolver.compute_content_hash(path)
                self.dispatcher.remove_file(self.ctx, path)
                self.dispatcher.index_file_guarded(self.ctx, path, observed_hash)
            else:
                self.dispatcher.remove_file(path)
                self.dispatcher.index_file(path)
            self._kick_cache_invalidation(path)
        except Exception as exc:
            logger.error("trigger_reindex failed for %s (%s)", path, type(exc).__name__)

    def _remove_file_from_index(self, path: Path) -> None:
        if self._reconcile_if_managed(path):
            return
        if path.suffix not in self.code_extensions:
            return
        logger.info("Removing from index: %s", path)
        if self.ctx is None:
            return
        if getattr(type(self.dispatcher), "index_file_guarded", None) is not None:
            self.dispatcher.remove_file(self.ctx, path)
        else:
            self.dispatcher.remove_file(path)
        self._kick_cache_invalidation(path)

    def remove_file_from_index(self, path: Path) -> None:
        self._remove_file_from_index(path)

    def _handle_file_move(self, old_path: Path, new_path: Path) -> None:
        if self._reconcile_if_managed(new_path):
            return
        if (
            old_path.suffix not in self.code_extensions
            or new_path.suffix not in self.code_extensions
        ):
            return
        if not new_path.exists():
            self._remove_file_from_index(old_path)
            return
        content_hash = self.path_resolver.compute_content_hash(new_path)
        logger.info("Moving in index: %s -> %s", old_path, new_path)
        if self.ctx is None:
            return
        if getattr(type(self.dispatcher), "index_file_guarded", None) is not None:
            self.dispatcher.move_file(self.ctx, old_path, new_path, content_hash)
        else:
            self.dispatcher.move_file(old_path, new_path, content_hash)
        self._kick_cache_invalidation(new_path)

    # ------------------------------------------------------------------
    # Watchdog event entry point

    def _is_indexable(self, path: Path) -> bool:
        return not _is_excluded(path) and path.suffix in self.code_extensions

    def admits(self, event: FileSystemEvent) -> bool:
        return not event.is_directory and any(
            self._is_indexable(path) for path in event_paths(event)
        )

    def on_any_event(self, event) -> None:
        if not self.admits(event):
            return
        if event.event_type == "moved":
            source, dest = Path(str(event.src_path)), Path(str(event.dest_path))
            # Only one end indexable: the move is a plain removal or addition.
            if not self._is_indexable(dest):
                event = FileDeletedEvent(str(source))
            elif not self._is_indexable(source):
                event = FileModifiedEvent(str(dest))
        elif event.event_type not in {"created", "modified", "deleted"}:
            return
        with self._lock:
            self._note_pending()
            self._pending.add(event)

    def on_changes(self, events: List[FileSystemEvent], keep_running: Callable[[], bool]) -> None:
        for event in events:
            self.on_any_event(event)

    def on_changes_lost(self, count: int) -> None:
        with self._lock:
            self._note_pending()
            self._pending.discard(count)


class FileWatcher:
    def __init__(
        self,
        root: Path,
        dispatcher: EnhancedDispatcher,
        query_cache=None,
        path_resolver: Optional[PathResolver] = None,
        ctx: Optional[RepoContext] = None,
        index_manager: Optional["GitAwareIndexManager"] = None,
    ):
        handler_ctx = ctx or RepoContext(
            repo_id=str(root.resolve()),
            sqlite_store=getattr(dispatcher, "sqlite_store", None),
            workspace_root=root,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                repository_id=str(root.resolve()),
                path=root,
                tracked_branch="main",
                name=root.name,
            ),
        )
        self._handler = _Handler(
            dispatcher, query_cache, path_resolver, ctx=handler_ctx, index_manager=index_manager
        )
        self._observer = BoundedObserver(self._handler)
        self._observer.watch(root)

    def start(self) -> None:
        self._observer.start()

    def stop(self) -> None:
        self._observer.stop()
        self._observer.join()
        self._handler.stop()
