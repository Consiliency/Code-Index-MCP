"""Bounded delivery between watchdog's emitter and the index watchers.

Watchdog puts every event on an unbounded queue before any handler runs, so a
handler that filters or debounces cannot stop the queue from growing while a
reconciliation is in progress. Blocking the emitter instead would only move the
backlog into watchdog's inotify buffer. The queue here never blocks the
emitter: it drops irrelevant events, keeps the latest change per path, and past
its limit discards the backlog and reports the loss, so that the consumer
rescans instead of trusting an incomplete list
(Consiliency/Code-Index-MCP#160).
"""

import logging
import queue
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from watchdog.events import (
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEvent,
)
from watchdog.observers import Observer
from watchdog.observers.api import EventDispatcher

from ..indexing.lock_registry import WriterWaitCancelled, lock_registry

logger = logging.getLogger(__name__)

#: The only events that can change an index. Passed to ``schedule`` so that
#: Linux never reports reads (opened, closed): queries, indexing and git would
#: otherwise create events themselves. Directory events are not needed. The
#: emitter adds watches for new directories on its own and reports a moved
#: directory as one move per file.
RECONCILE_EVENT_TYPES = [
    FileCreatedEvent,
    FileModifiedEvent,
    FileDeletedEvent,
    FileMovedEvent,
]

#: Distinct changes kept while the consumer is busy. More than this and a
#: rescan is cheaper than replaying them.
MAX_PENDING_CHANGES = 4096


def event_paths(event: FileSystemEvent) -> Tuple[Path, ...]:
    """Every path an event concerns: both ends of a move, destination first."""
    source = Path(str(event.src_path))
    if event.event_type == "moved":
        return (Path(str(event.dest_path)), source)
    return (source,)


@dataclass(frozen=True)
class Changes:
    """One drained backlog. ``shed`` counts events that were discarded."""

    events: List[FileSystemEvent]
    shed: int = 0


class ChangeBuffer:
    """Ordered, per-path coalescing backlog that holds at most ``limit`` events.

    A later create, modify or delete replaces the pending one for the same
    path. It never replaces across a move of that path, so replaying the buffer
    in order gives the same result as replaying every event.

    Reaching the limit empties the buffer. Until the next ``take`` everything
    is only counted, because the rescan that follows covers it. Not
    thread-safe; the owner holds a lock.
    """

    def __init__(self, limit: int = MAX_PENDING_CHANGES) -> None:
        self._limit = limit
        self._reset()

    def _reset(self) -> None:
        self._events: List[FileSystemEvent] = []
        self._latest: Dict[Any, int] = {}
        self._shed = 0

    def __len__(self) -> int:
        return len(self._events) or int(self._shed > 0)

    def add(self, event: FileSystemEvent) -> None:
        if self._shed:
            self._shed += 1
            return
        moved = event.event_type == "moved"
        index = self._latest.get(event.src_path)
        if not moved and index is not None and self._events[index].event_type != "moved":
            self._events[index] = event
            return
        if len(self._events) >= self._limit:
            self.discard()
            self._shed += 1
            return
        self._latest[event.src_path] = len(self._events)
        if moved:
            self._latest[event.dest_path] = len(self._events)
        self._events.append(event)

    def discard(self, lost: int = 0) -> None:
        """Drop the backlog and record it, plus ``lost`` events, as shed."""
        shed = self._shed + len(self._events) + lost
        self._reset()
        self._shed = shed

    def take(self) -> Changes:
        changes = Changes(self._events, self._shed)
        self._reset()
        return changes


class BoundedEventQueue(queue.Queue):
    """Drop-in for watchdog's event queue; ``get`` returns the whole backlog.

    ``put`` never blocks. A stop request is always accepted and is returned
    before any backlog, so a saturated observer still stops promptly.
    """

    def __init__(self, admits: Callable[[FileSystemEvent], bool], limit: int) -> None:
        self._admits = admits
        self._buffer = ChangeBuffer(limit)
        self._stopping = False
        super().__init__()

    def put(self, item: Any, block: bool = True, timeout: Optional[float] = None) -> None:
        # Outside the lock: the filter runs on the emitter's thread.
        if item is EventDispatcher.stop_event or self._admits(item[0]):
            super().put(item, block, timeout)

    def _qsize(self) -> int:
        return len(self._buffer) + int(self._stopping)

    def _put(self, item: Any) -> None:
        if item is EventDispatcher.stop_event:
            self._stopping = True
        else:
            self._buffer.add(item[0])

    def _get(self) -> Any:
        return EventDispatcher.stop_event if self._stopping else self._buffer.take()


class ChangeHandler(Protocol):
    """What :class:`BoundedObserver` needs from a watcher."""

    def admits(self, event: FileSystemEvent) -> bool:
        """Cheap path-only filter, called on the emitter thread for every event."""

    def on_changes(self, events: List[FileSystemEvent], keep_running: Callable[[], bool]) -> None:
        """Reconcile one backlog, in order; give up once ``keep_running`` is false."""

    def on_changes_lost(self, count: int) -> None:
        """Arrange a rescan because ``count`` events cannot be replayed."""


class BoundedObserver(Observer):  # type: ignore[misc, valid-type]
    """Observer for one handler with a bounded, coalescing backlog.

    Changes that arrive while the handler is reconciling collect in the queue
    and reach it together afterwards, as one follow-up.
    """

    def __init__(self, handler: ChangeHandler, *, limit: int = MAX_PENDING_CHANGES) -> None:
        super().__init__()
        self._change_handler = handler
        self._changes = BoundedEventQueue(handler.admits, limit)

    @property
    def event_queue(self) -> BoundedEventQueue:
        return self._changes

    def watch(self, root: Path) -> None:
        self.schedule(
            self._change_handler, str(root), recursive=True, event_filter=RECONCILE_EVENT_TYPES
        )

    def dispatch_events(self, event_queue: BoundedEventQueue) -> None:
        changes = event_queue.get(block=True)
        if changes is EventDispatcher.stop_event:
            return
        lost = changes.shed
        if lost:
            logger.warning(
                "Watcher backlog passed its limit; discarded %d event(s) and requesting a rescan",
                lost,
            )
        else:
            try:
                # Stopping this observer must not wait out another process's build.
                with lock_registry.waits_end_with(self.stopped_event):
                    self._change_handler.on_changes(changes.events, self.should_keep_running)
                return
            except WriterWaitCancelled:
                return  # The watch ended, so there is nothing left to recover.
            except Exception as exc:
                lost = len(changes.events)
                logger.warning(
                    "Watcher could not reconcile %d event(s) (%s); requesting a rescan",
                    lost,
                    type(exc).__name__,
                )
        self._change_handler.on_changes_lost(lost)
