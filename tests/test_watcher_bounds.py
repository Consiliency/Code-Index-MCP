"""Watcher event delivery stays bounded and loses nothing (Consiliency/Code-Index-MCP#160)."""

import logging
import random
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from watchdog.events import (
    FileClosedEvent,
    FileClosedNoWriteEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileOpenedEvent,
)

import mcp_server.watcher_multi_repo as watcher_module
from mcp_server.cli import repository_commands
from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.health import repository_readiness
from mcp_server.indexing.lock_registry import lock_registry
from mcp_server.storage.git_index_manager import IndexSyncResult
from mcp_server.storage.store_registry import StoreRegistry
from mcp_server.watcher import sweeper as sweeper_module
from mcp_server.watcher.file_watcher import _Handler
from mcp_server.watcher.ref_poller import RefPoller
from mcp_server.watcher.sweeper import WatcherSweeper
from mcp_server.watcher_multi_repo import MultiRepositoryHandler, MultiRepositoryWatcher
from tests.test_v13_data_storage import runtime  # noqa: F401 - fixture

#: Above the queue limit, and few enough to write in about a second.
CHURN_FILES = 4500
DEPTH_LIMIT = 4097  # MAX_PENDING_CHANGES plus a stop request


def _wait(condition, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _commit(repo, message):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", message], cwd=repo, check=True)


class _Stalled:
    """A live watcher on a real repository whose first reconciliation is held open.

    The held call has already read Git, so it cannot pick up later commits.
    The commit monitor is off: only the watcher's own recovery can index them.
    """

    def __init__(self, runtime, monkeypatch):  # noqa: F811
        self.repo, self.registry, self.repo_id, _store, self.manager = runtime
        (self.repo / ".gitignore").write_text("out_custom/\n")
        for index in range(8):  # keep later changes below the full-rebuild share
            (self.repo / f"stable{index}.py").write_text(f"stable_{index} = {index}\n")
        (self.repo / "edited.py").write_text("before_edit = 1\n")
        (self.repo / "removed.py").write_text("removed_value = 1\n")
        _commit(self.repo, "baseline")
        assert self.manager.rebuild_repository_index(self.repo_id).action == "full_index"
        self.manager.store_registry = StoreRegistry.for_registry(self.registry)
        resolver = RepoResolver(self.registry, self.manager.store_registry)
        self.manager.repo_resolver = resolver
        self.entered, self.release, self.syncs = threading.Event(), threading.Event(), 0
        self.later_syncs_work = True
        real_sync = self.manager.sync_repository_index

        def stalled_sync(*args, **kwargs):
            self.syncs += 1
            if self.syncs > 1 and not self.later_syncs_work:
                return IndexSyncResult(action="refused", commit="")
            result = real_sync(*args, **kwargs)
            self.entered.set()
            assert self.release.wait(60)
            return result

        monkeypatch.setattr(self.manager, "sync_repository_index", stalled_sync)
        self.watcher = MultiRepositoryWatcher(
            self.registry, self.manager.dispatcher, self.manager, repo_resolver=resolver
        )
        monkeypatch.setattr(self.watcher.git_monitor, "start", lambda: None)
        self.watcher.start_watching_all()
        self.observer = self.watcher.observers[self.repo_id]

    def stall(self):
        (self.repo / "trigger.py").write_text("trigger = 1\n")
        assert self.entered.wait(10)

    def churn(self):
        """Write distinct ignored paths; return the greatest queue depth seen."""
        out = self.repo / "out_custom"
        out.mkdir()
        depth = 0
        for index in range(CHURN_FILES):
            (out / f"object{index}.py").write_text("x = 1\n")
            depth = max(depth, self.observer.event_queue.qsize())
        self.settle()
        return max(depth, self.observer.event_queue.qsize())

    def settle(self):
        """The producer is done once every buffer upstream of the queue is empty."""
        emitter = next(iter(self.observer.emitters))
        upstream = getattr(emitter, "_inotify", None)
        if upstream is not None:
            assert _wait(lambda: not upstream._queue._queue), "the emitter is blocked"
        time.sleep(0.2)

    def queued(self):
        return {Path(e.src_path).name for e in list(self.observer.event_queue._buffer._events)}

    def has_row(self, name):
        store = self.manager._resolve_ctx(self.repo_id).sqlite_store
        return store.get_file_id_by_path(name) is not None

    def finds(self, text):
        return bool(self.manager._resolve_ctx(self.repo_id).sqlite_store.search_code_fts(text))

    def close(self):
        self.release.set()
        if self.watcher.running:
            self.watcher.stop_watching_all()


@pytest.fixture
def stalled(runtime, monkeypatch):  # noqa: F811
    live = _Stalled(runtime, monkeypatch)
    try:
        yield live
    finally:
        live.close()


def test_distinct_path_churn_stays_bounded_and_rows_end_up_correct(stalled, caplog):
    stalled.stall()
    depth = stalled.churn()
    assert depth <= DEPTH_LIMIT
    assert stalled.syncs == 1, "churn must not start work while reconciliation is stalled"

    # Only the rescan may index these: an event that arrives late must not hide its absence.
    stalled.later_syncs_work = False
    # These events arrive while the backlog is already being discarded.
    (stalled.repo / "edited.py").write_text("after_edit_value = 2\n")
    (stalled.repo / "added.py").write_text("added_value = 3\n")
    (stalled.repo / "removed.py").unlink()
    _commit(stalled.repo, "changes during the stall")
    assert not stalled.has_row("added.py")

    stalled.release.set()
    assert _wait(lambda: stalled.has_row("added.py")), "the discarded changes were never indexed"
    assert "Watcher backlog passed its limit" in caplog.text
    assert stalled.finds("after_edit_value")
    assert not stalled.finds("before_edit")
    assert not stalled.has_row("removed.py")
    assert stalled.has_row("stable0.py")
    assert stalled.observer.event_queue.qsize() <= DEPTH_LIMIT


@pytest.mark.parametrize("action", ["stop", "unregister"])
def test_stop_and_unregister_are_clean_while_saturated(stalled, action):
    stalled.stall()
    stalled.churn()
    emitters = list(stalled.observer.emitters)
    # Retirement waits for the reconciliation in progress, nothing more.
    releaser = threading.Timer(0.3, stalled.release.set)
    releaser.start()
    started = time.monotonic()
    if action == "stop":
        stalled.watcher.stop_watching_all()
    else:
        stalled.watcher.remove_repository(stalled.repo_id)
        # The call itself waits only briefly for a slow writer.
        stalled.watcher._retirements[stalled.repo_id].join(20)
    assert time.monotonic() - started < 20
    releaser.join()
    assert not stalled.observer.is_alive()
    assert not any(emitter.is_alive() for emitter in emitters)
    assert stalled.syncs == 1, "the saturated backlog must be abandoned"
    assert stalled.repo_id not in stalled.watcher.observers
    if action == "unregister":
        assert stalled.registry.get(stalled.repo_id) is None


def test_changes_during_reconciliation_become_one_follow_up(stalled):
    stalled.stall()
    for index in range(8):
        (stalled.repo / f"stable{index}.py").write_text(f"changed_{index} = {index}\n")
        time.sleep(0.01)
    assert _wait(lambda: "stable7.py" in stalled.queued()), "events never arrived"
    stalled.settle()
    stalled.release.set()
    assert _wait(lambda: stalled.syncs == 2)
    time.sleep(0.5)
    assert stalled.syncs == 2


# ---------------------------------------------------------------------------
# Recovery by the rescans alone, without a ref poller
# ---------------------------------------------------------------------------


@pytest.fixture
def idle(runtime, monkeypatch):  # noqa: F811
    """An indexed repository and a watcher whose threads the test drives itself."""
    repo, registry, repo_id, _store, manager = runtime
    for index in range(8):  # keep later changes below the full-rebuild share
        (repo / f"stable{index}.py").write_text(f"stable_{index} = {index}\n")
    _commit(repo, "baseline")
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    manager.store_registry = StoreRegistry.for_registry(registry)
    resolver = RepoResolver(registry, manager.store_registry)
    manager.repo_resolver = resolver
    watcher = MultiRepositoryWatcher(registry, manager.dispatcher, manager, repo_resolver=resolver)
    real_full = manager._full_index
    full = Mock(side_effect=AssertionError("recovery must not start a full rebuild"))
    monkeypatch.setattr(manager, "_full_index", full)
    live = SimpleNamespace(
        repo=repo, registry=registry, repo_id=repo_id, manager=manager, watcher=watcher, full=full
    )
    live.info = lambda: registry.get(repo_id)
    live.rescan = lambda: watcher.sweeper._run_due_rescans(float("inf"))
    live.is_open = lambda: repo_id in watcher.sweeper._rescans
    live.report = lambda commit: watcher._sync_admitted_repository(
        repo_id, commit, registry.get(repo_id), threading.Event()
    )
    live.event = lambda name: MultiRepositoryHandler(
        repo_id, repo, watcher, SimpleNamespace(registry_entry=registry.get(repo_id))
    ).on_changes([FileModifiedEvent(str(repo / name))], lambda: True)
    live.allow_full = lambda: full.configure_mock(side_effect=real_full)

    def commit_file(name, text):
        (repo / name).write_text(text)
        _commit(repo, name)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    live.commit_file = commit_file
    try:
        yield live
    finally:
        watcher.executor.shutdown(wait=True)


@pytest.mark.parametrize("name", ["added.py", "picture.unindexed"])
@pytest.mark.parametrize("raises", [False, True])
def test_commit_whose_sync_failed_is_indexed_by_the_recovery_worker(
    idle, monkeypatch, name, raises
):
    """The commit monitor reports a commit once; a row may not even differ."""
    head = idle.commit_file(name, "added_value = 1\n")
    failure = TimeoutError("synthetic") if raises else None
    failed = IndexSyncResult(action="failed", commit=head, error="synthetic")
    with monkeypatch.context() as patch:
        sync = Mock(side_effect=failure, return_value=failed)
        patch.setattr(idle.manager, "sync_repository_index", sync)
        idle.report(head)
        assert sync.call_count == 1
    assert idle.info().last_indexed_commit != head
    idle.rescan()
    assert idle.info().last_indexed_commit == head
    assert not idle.is_open()


@pytest.mark.parametrize("action", ["failed", "refused"])
def test_unindexed_commit_stays_open_until_it_is_synced(idle, monkeypatch, action):
    head = idle.commit_file("picture.unindexed", "x\n")
    unsynced = IndexSyncResult(action=action, commit=head, error="synthetic")
    with monkeypatch.context() as patch:
        patch.setattr(idle.manager, "sync_repository_index", Mock(return_value=unsynced))
        idle.watcher.request_rescan(idle.repo_id)
        idle.rescan()
        assert idle.is_open()
    idle.rescan()
    assert idle.info().last_indexed_commit == head
    assert not idle.is_open()


@pytest.mark.parametrize("trigger", ["event", "report"])
def test_change_seen_while_git_cannot_be_read_is_recovered(idle, monkeypatch, trigger):
    """``git status`` failing or timing out looks like an unregistered repository."""
    head = idle.commit_file("added.py", "added_value = 1\n")
    with monkeypatch.context() as patch:
        patch.setattr(repository_readiness, "_observe_git_state", lambda _path: (None, None, False))
        if trigger == "event":
            idle.event("added.py")
        else:
            idle.report(head)
        assert idle.info().last_indexed_commit != head
        assert idle.is_open()
    idle.rescan()
    assert idle.info().last_indexed_commit == head
    assert not idle.is_open()


@pytest.mark.parametrize("trigger", ["event", "report"])
@pytest.mark.parametrize("name", ["later.py", "picture.unindexed"])
def test_commit_made_during_a_build_is_built_after_that_build_fails(
    idle, monkeypatch, name, trigger
):
    """HEAD moving makes the build fail, and the monitor reports the new commit only once."""
    first = idle.commit_file("first.py", "first_value = 1\n")
    idle.allow_full()
    real_checkpoint, real_acquire = idle.manager._rebuild_checkpoint, lock_registry.acquire
    later = []

    def busy(*args, **kwargs):
        return real_acquire(*args, **{**kwargs, "timeout": 0.2})

    def checkpoint(stage):
        real_checkpoint(stage)
        if stage == "before_replacement" and not later:
            later.append(idle.commit_file(name, "later_value = 1\n"))
            if trigger == "event":
                idle.event(name if name.endswith(".py") else "first.py")
            else:
                with monkeypatch.context() as patch:
                    patch.setattr(lock_registry, "acquire", busy)
                    reporter = threading.Thread(target=idle.report, args=(later[0],))
                    reporter.start()
                    reporter.join()
            assert idle.is_open()
            idle.rescan()  # waits: the build is still running
            assert idle.is_open()

    monkeypatch.setattr(idle.manager, "_rebuild_checkpoint", checkpoint)
    idle.report(first)
    assert idle.info().staleness_reason == "partial_index_failure"
    idle.full.assert_not_called()

    idle.rescan()
    assert idle.full.call_count == 1
    assert idle.info().last_indexed_commit == later[0]
    assert idle.info().staleness_reason is None
    assert not idle.is_open()


def test_a_commit_that_does_not_build_is_rebuilt_by_no_later_trigger(idle, monkeypatch):
    """One build per commit, however often its recovery is requested (Code-Index-MCP#145)."""
    builds = []

    def checkpoint(stage):
        if stage == "before_replacement":
            builds.append(stage)
            raise RuntimeError("synthetic")

    idle.allow_full()
    monkeypatch.setattr(idle.manager, "_rebuild_checkpoint", checkpoint)
    first = idle.commit_file("first.py", "first_value = 1\n")
    idle.report(first)
    assert len(builds) == 1
    for _ in range(3):
        idle.watcher.request_rescan(idle.repo_id)
        idle.rescan()
        assert not idle.is_open()
    assert len(builds) == 1

    # A new commit: the rescan happens to be earlier than the monitor's report.
    second = idle.commit_file("second.py", "second_value = 1\n")
    idle.watcher.request_rescan(idle.repo_id)
    for _ in range(3):
        idle.rescan()
    idle.report(second)
    assert len(builds) == 2
    assert not idle.is_open()

    idle.report(idle.commit_file("third.py", "third_value = 1\n"))
    assert len(builds) == 3


def _fail_a_build(idle, monkeypatch):
    def checkpoint(stage):
        if stage == "before_replacement":
            raise RuntimeError("synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(idle.manager, "_rebuild_checkpoint", checkpoint)
        idle.report(idle.commit_file("first.py", "first_value = 1\n"))
    assert idle.info().staleness_reason == "partial_index_failure"


def _commit_after_a_failed_build(idle, monkeypatch):
    """Leave the index failed at one commit, with a newer one waiting for a rescan."""
    _fail_a_build(idle, monkeypatch)
    head = idle.commit_file("second.py", "second_value = 1\n")
    idle.watcher.request_rescan(idle.repo_id)
    return head


@pytest.mark.parametrize("before", ["watching", "restart", "refused sync"])
@pytest.mark.parametrize("failed", [True, False])
def test_a_commit_made_while_disabled_is_indexed_once_enabled(idle, monkeypatch, failed, before):
    """The commit monitor saw it go by, and without a ref poller nothing else asks for it."""
    watcher, repo_id = idle.watcher, idle.repo_id
    if failed:
        _fail_a_build(idle, monkeypatch)
        idle.allow_full()
    watcher.running = True
    watcher.git_monitor.registry_callback = None  # starts no observer
    watcher.watchers[repo_id] = SimpleNamespace(ctx=SimpleNamespace(registry_entry=idle.info()))
    sync = Mock(wraps=idle.manager.sync_repository_index)
    monkeypatch.setattr(idle.manager, "sync_repository_index", sync)

    def poll():
        for _ in range(3):
            watcher.git_monitor._check_repositories()
            for future, _retired in watcher._pending_syncs.get(repo_id, []):
                future.result(timeout=60)

    poll()
    config = idle.repo / ".mcp-index.json"
    with (idle.repo / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write(".mcp-index.json\n")
    config.write_text('{"enabled": false}')
    head = idle.commit_file("second.py", "second_value = 1\n")
    if before == "restart":
        watcher.git_monitor.last_commits.clear()
    elif before == "refused sync":  # reported, then disabled while it waited for the lock
        watcher.git_monitor.last_commits[repo_id] = head
    poll()
    sync.assert_not_called()
    config.write_text("{}")
    poll()
    assert idle.info().last_indexed_commit == head
    assert not idle.info().staleness_reason
    sync.assert_called_once()


@pytest.mark.parametrize("stopping", [None, "sweeper", "service"])
def test_no_failed_index_is_rebuilt_after_stop_was_requested(idle, monkeypatch, stopping):
    head = _commit_after_a_failed_build(idle, monkeypatch)

    def read_head(_path):  # stop arrives while HEAD is being read
        if stopping == "sweeper":
            idle.watcher.sweeper._stop_event.set()
        elif stopping == "service":
            idle.manager.request_shutdown()
        return head

    sync = Mock(return_value=IndexSyncResult(action="failed", commit=head, error="synthetic"))
    monkeypatch.setattr(idle.manager, "sync_repository_index", sync)
    monkeypatch.setattr(idle.watcher.git_monitor, "_get_current_commit", read_head)
    idle.rescan()
    assert sync.called is (stopping is None)


def test_a_hanging_head_read_keeps_the_rescan_open(idle, monkeypatch):
    head = _commit_after_a_failed_build(idle, monkeypatch)
    idle.allow_full()
    real_run = subprocess.run

    def hang(command, *args, **kwargs):
        if command == ["git", "rev-parse", "HEAD"] and kwargs.get("timeout"):
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return real_run(command, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", hang)
        idle.rescan()
    idle.full.assert_not_called()
    assert idle.is_open()

    idle.rescan()
    assert idle.info().last_indexed_commit == head
    assert not idle.is_open()


@pytest.mark.parametrize("stopping", [False, True])
def test_no_rescan_is_requested_once_the_service_shuts_down(idle, monkeypatch, stopping):
    """Shutdown cancels lock waits, which looks like any other failed sync."""
    head = idle.commit_file("added.py", "added_value = 1\n")
    if stopping:
        idle.manager.request_shutdown()
    cancelled = Mock(side_effect=TimeoutError("synthetic"))
    monkeypatch.setattr(idle.manager, "sync_repository_index", cancelled)
    idle.report(head)
    cancelled.assert_called_once()
    assert idle.is_open() is not stopping


def test_stop_ends_a_commit_sync_that_waits_for_the_writer_lock(idle, monkeypatch):
    watcher, repo_id = idle.watcher, idle.repo_id
    head = idle.commit_file("added.py", "added_value = 1\n")
    watcher.running = True
    watcher.watchers[repo_id] = SimpleNamespace(ctx=SimpleNamespace(registry_entry=idle.info()))
    waiting = threading.Event()
    check_wait = lock_registry._check_wait
    monkeypatch.setattr(
        lock_registry, "_check_wait", lambda *args: waiting.set() or check_wait(*args)
    )
    stopper = threading.Thread(target=watcher.stop_watching_all)
    with lock_registry.acquire(repo_id, repo_path=idle.repo):
        watcher.on_git_commit(repo_id, head)
        assert waiting.wait(5)
        stopper.start()
        stopper.join(5)
        ended = not stopper.is_alive()
    stopper.join()
    assert ended
    assert idle.info().last_indexed_commit != head


@pytest.mark.parametrize("kind", ["RefPoller", "FileWatcher"])
def test_stop_ends_a_sync_of_another_worker_that_waits_for_the_writer_lock(
    idle, monkeypatch, caplog, kind
):
    head = idle.commit_file("added.py", "added_value = 1\n")
    waiting = threading.Event()
    check_wait = lock_registry._check_wait
    monkeypatch.setattr(
        lock_registry, "_check_wait", lambda *args: waiting.set() or check_wait(*args)
    )
    with lock_registry.acquire(idle.repo_id, repo_path=idle.repo):
        if kind == "RefPoller":
            worker = RefPoller(
                idle.registry, idle.manager, idle.manager.dispatcher, idle.watcher.repo_resolver
            )
            worker.start()
        else:
            ctx = idle.watcher.repo_resolver.resolve(idle.repo)
            worker = _Handler(idle.manager.dispatcher, ctx=ctx, index_manager=idle.manager)
            worker.on_any_event(FileModifiedEvent(str(idle.repo / "added.py")))
        assert waiting.wait(20)
        stopper = threading.Thread(target=worker.stop)
        stopper.start()
        stopper.join(5)
        ended = not stopper.is_alive()
    stopper.join()
    assert ended
    assert idle.info().last_indexed_commit != head
    assert "WriterWaitCancelled" not in caplog.text


def test_repository_watch_indexes_a_commit_made_before_it_started(idle, monkeypatch):
    head = idle.commit_file("added.py", "added_value = 1\n")
    monkeypatch.setattr(repository_commands, "RepositoryRegistry", lambda: idle.registry)
    monkeypatch.setattr(repository_commands, "GitAwareIndexManager", lambda *_, **__: idle.manager)
    deadline, real_sleep = time.monotonic() + 20, time.sleep

    def sleep(seconds):  # Ctrl+C once the commit is indexed
        if threading.current_thread() is threading.main_thread() and (
            idle.info().last_indexed_commit == head or time.monotonic() > deadline
        ):
            raise KeyboardInterrupt
        real_sleep(min(seconds, 0.05))

    monkeypatch.setattr(time, "sleep", sleep)
    repository_commands.watch.callback(watch_all=True, daemon=True)
    assert idle.info().last_indexed_commit == head
    assert not [thread for thread in threading.enumerate() if thread.name == "RefPoller"]


def test_stopping_repository_watch_stops_a_running_build(idle, monkeypatch):
    head = idle.commit_file("added.py", "added_value = 1\n")
    monkeypatch.setattr(repository_commands, "RepositoryRegistry", lambda: idle.registry)
    monkeypatch.setattr(repository_commands, "GitAwareIndexManager", lambda *_, **__: idle.manager)
    building, asked = threading.Event(), []

    def build(*_args, **_kwargs):  # runs until the shutdown request, as a large build does
        building.set()
        asked.append(idle.manager._shutdown.wait(20))
        raise RuntimeError("synthetic: stopped")

    monkeypatch.setattr(idle.manager, "sync_repository_index", build)
    real_sleep = time.sleep

    def sleep(seconds):  # Ctrl+C as soon as the build runs
        if threading.current_thread() is threading.main_thread() and building.wait(20):
            raise KeyboardInterrupt
        real_sleep(min(seconds, 0.05))

    monkeypatch.setattr(time, "sleep", sleep)
    repository_commands.watch.callback(watch_all=True, daemon=True)
    assert asked == [True]
    assert idle.info().last_indexed_commit != head


# ---------------------------------------------------------------------------
# Kernel-side filter and backlog
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self):
        self.seen, self.batches, self.lost = [], [], []
        self.fail = False

    def admits(self, event):
        self.seen.append(event)
        return True

    def on_changes(self, events, keep_running):
        if self.fail:
            raise OSError("synthetic")
        self.batches.append(events)

    def on_changes_lost(self, count):
        self.lost.append(count)

    def saw(self, kind, *paths):
        return any(
            isinstance(e, kind)
            and [str(p) for p in paths] == [e.src_path, e.dest_path][: len(paths)]
            for e in list(self.seen)
        )


@pytest.fixture
def recorded(tmp_path):
    from mcp_server.watcher.event_queue import BoundedObserver

    root = tmp_path / "tree"
    root.mkdir()
    (root / "seed.py").write_text("x = 1\n")
    handler = _Recorder()
    observer = BoundedObserver(handler)
    observer.watch(root)
    observer.start()
    try:
        yield root, handler, observer
    finally:
        observer.stop()
        observer.join()


def test_reads_raise_no_events(recorded):
    root, handler, _observer = recorded
    for _ in range(20):
        (root / "seed.py").read_text()
    (root / "marker.py").write_text("x = 1\n")
    assert _wait(lambda: handler.saw(FileModifiedEvent, root / "marker.py"))
    assert not any(
        isinstance(e, (FileOpenedEvent, FileClosedEvent, FileClosedNoWriteEvent)) or e.is_directory
        for e in handler.seen
    )
    assert not any(e.src_path == str(root / "seed.py") for e in handler.seen)


def test_filter_keeps_directory_trees_covered(recorded, tmp_path):
    root, handler, _observer = recorded
    nested = root / "new" / "deeper"
    nested.mkdir(parents=True)
    (nested / "created.py").write_text("x = 1\n")
    assert _wait(lambda: handler.saw(FileCreatedEvent, nested / "created.py"))

    (root / "new").rename(root / "renamed")
    moved = root / "renamed" / "deeper"
    assert _wait(lambda: handler.saw(FileMovedEvent, nested / "created.py", moved / "created.py"))
    (moved / "later.py").write_text("x = 1\n")
    assert _wait(lambda: handler.saw(FileCreatedEvent, moved / "later.py"))

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "arrived.py").write_text("x = 1\n")
    outside.rename(root / "arrived")
    assert _wait(lambda: handler.saw(FileCreatedEvent, root / "arrived" / "arrived.py"))


def test_failed_batch_requests_a_rescan_and_keeps_observing(recorded, caplog):
    root, handler, observer = recorded
    handler.fail = True
    with caplog.at_level(logging.WARNING):
        (root / "one.py").write_text("x = 1\n")
        assert _wait(lambda: handler.lost)
    assert "requesting a rescan" in caplog.text
    handler.fail = False
    (root / "two.py").write_text("x = 1\n")
    assert _wait(lambda: handler.batches)
    assert observer.is_alive()


def test_replaying_the_coalesced_backlog_matches_the_file_tree():
    """Any sequence of writes, deletes and moves leaves the same index as the tree."""
    from mcp_server.watcher.event_queue import ChangeBuffer

    for seed in range(300):
        rng = random.Random(seed)
        names = ["a", "b", "c", "d"]
        tree = {name: 0 for name in names[:2]}
        index = dict(tree)
        buffer = ChangeBuffer(limit=1000)
        for step in range(1, 40):
            name = rng.choice(names)
            if name in tree and rng.random() < 0.3:
                del tree[name]
                buffer.add(FileDeletedEvent(name))
            elif name in tree and rng.random() < 0.5:
                target = rng.choice([other for other in names if other != name])
                tree[target] = tree.pop(name)
                buffer.add(FileMovedEvent(name, target))
            else:
                buffer.add((FileModifiedEvent if name in tree else FileCreatedEvent)(name))
                tree[name] = step
        for event in buffer.take().events:
            if event.event_type == "moved":
                index.pop(event.src_path, None)
                if event.dest_path in tree:
                    index[event.dest_path] = tree[event.dest_path]
            elif event.event_type == "deleted":
                index.pop(event.src_path, None)
            elif event.src_path in tree:
                index[event.src_path] = tree[event.src_path]
        assert index == tree, seed


def test_full_buffer_counts_everything_it_discards():
    from mcp_server.watcher.event_queue import ChangeBuffer

    buffer = ChangeBuffer(limit=3)
    for index in range(10):
        buffer.add(FileCreatedEvent(f"{index}.py"))
        assert len(buffer) <= 3
    changes = buffer.take()
    assert (changes.events, changes.shed) == ([], 10)
    buffer.add(FileCreatedEvent("next.py"))
    assert [e.src_path for e in buffer.take().events] == ["next.py"]


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _direct_handler(tmp_path, monkeypatch):
    parent = Mock(repo_resolver=None)
    ctx = SimpleNamespace(tracked_branch="main")
    handler = MultiRepositoryHandler("repo-1", tmp_path, parent, ctx=ctx)
    monkeypatch.setattr(handler, "_get_current_branch", lambda: "main")
    calls = []
    monkeypatch.setattr(handler, "_remove_with_ctx", lambda p: calls.append(("remove", p.name)))
    monkeypatch.setattr(
        handler, "_trigger_reindex_with_ctx", lambda p: calls.append(("index", p.name))
    )
    return handler, calls


def test_ignore_rules_are_read_once_per_batch_and_stay_current(tmp_path, monkeypatch):
    handler, _calls = _direct_handler(tmp_path, monkeypatch)
    builds = Mock(wraps=watcher_module.build_walker_filter)
    monkeypatch.setattr(watcher_module, "build_walker_filter", builds)
    batch = [FileModifiedEvent(str(tmp_path / f"{i}.py")) for i in range(50)]
    handler.on_changes(batch, lambda: True)
    assert builds.call_count == 1
    (tmp_path / ".gitignore").write_text("late/\n")
    handler.on_changes(batch, lambda: True)
    assert handler._gitignore_filter(tmp_path / "late" / "x.py")


def _managed_handler(root):
    parent = Mock()
    parent.repo_resolver = Mock(spec=RepoResolver)
    ctx = SimpleNamespace(registry_entry=SimpleNamespace(registration_id="r"))
    handler = MultiRepositoryHandler("repo-1", root, parent, ctx=ctx)
    handler._refresh_context = Mock(return_value=True)
    return handler, parent


def test_managed_batch_reads_ignore_rules_a_fixed_number_of_times(tmp_path, monkeypatch):
    handler, _parent = _managed_handler(tmp_path)
    builds = Mock(wraps=watcher_module.build_walker_filter)
    monkeypatch.setattr(watcher_module, "build_walker_filter", builds)
    (tmp_path / ".gitignore").write_text("hidden/\n")
    hidden = [FileModifiedEvent(str(tmp_path / "hidden" / f"{i}.py")) for i in range(50)]
    handler.on_changes(hidden, lambda: True)
    assert builds.call_count == 1


def test_excluded_paths_never_enter_the_queue(tmp_path):
    """A rebuild's own writes must not fill the backlog and discard real changes."""
    from mcp_server.watcher.event_queue import BoundedEventQueue

    handler, _parent = _managed_handler(tmp_path)
    queue = BoundedEventQueue(handler.admits, 4)
    for index in range(20):
        for folder in (".mcp-index", ".git"):
            queue.put((FileModifiedEvent(str(tmp_path / folder / f"{index}.db")), None))
    assert queue.qsize() == 0
    queue.put((FileModifiedEvent(str(tmp_path / "a.py")), None))
    changes = queue.get(timeout=1)
    assert (len(changes.events), changes.shed) == (1, 0)


def test_direct_move_with_one_ignored_end_is_a_removal_or_an_addition(tmp_path, monkeypatch):
    (tmp_path / ".gitignore").write_text("hidden/\n")
    handler, calls = _direct_handler(tmp_path, monkeypatch)
    seen, hidden = str(tmp_path / "seen.py"), str(tmp_path / "hidden" / "gone.py")
    handler.on_changes([FileMovedEvent(seen, hidden)], lambda: True)
    handler.on_changes([FileMovedEvent(hidden, seen)], lambda: True)
    assert calls == [("remove", "seen.py"), ("index", "seen.py")]


def test_reconciliation_that_raised_is_handed_to_the_recovery_worker(tmp_path):
    handler, parent = _managed_handler(tmp_path)
    parent.index_manager.sync_repository_index.side_effect = TimeoutError("writer is busy")
    handler.on_changes([FileModifiedEvent(str(tmp_path / "a.py"))], lambda: True)
    parent.request_rescan.assert_called_once_with("repo-1")
    parent.mark_repository_changed.assert_not_called()


@pytest.mark.parametrize(
    ("action", "code", "recovers"),
    [
        ("failed", None, True),
        ("refused", "unregistered_repository", True),  # Git could not be read
        ("refused", "index_locked", True),
        ("refused", "stale_commit", False),  # uncommitted edits
        ("refused", None, False),
        ("wrong_branch", "wrong_branch", False),
        ("up_to_date", None, False),
    ],
)
def test_only_a_temporary_sync_failure_requests_a_rescan(tmp_path, action, code, recovers):
    handler, parent = _managed_handler(tmp_path)
    parent.index_manager.sync_repository_index.return_value = IndexSyncResult(
        action=action, commit="", code=code
    )
    handler.on_changes([FileModifiedEvent(str(tmp_path / "a.py"))], lambda: True)
    assert parent.request_rescan.called is recovers


_WATCHED = {"registration_id": "r", "active": True, "auto_sync": True, "staleness_reason": None}


def _resolving_handler(root):
    parent = Mock()
    parent.repo_resolver = Mock(spec=RepoResolver)
    ctx = SimpleNamespace(repo_id="repo-1", registry_entry=SimpleNamespace(**_WATCHED))
    return MultiRepositoryHandler("repo-1", root, parent, ctx=ctx), parent


@pytest.mark.parametrize(
    ("entry", "recovers"),
    [
        (OSError("synthetic"), True),
        ({"staleness_reason": "index_publication_pending"}, True),
        ({"staleness_reason": "partial_index_failure"}, False),
        ({"staleness_reason": "index_publication_pending", "registration_id": "new"}, False),
        ({"active": False}, False),
        ({"auto_sync": False}, False),
    ],
)
def test_only_a_temporary_context_failure_requests_a_rescan(tmp_path, entry, recovers):
    handler, parent = _resolving_handler(tmp_path)
    if isinstance(entry, Exception):
        parent.repo_resolver.resolve.side_effect = entry
    else:
        parent.repo_resolver.resolve.return_value = SimpleNamespace(
            repo_id="repo-1", registry_entry=SimpleNamespace(**{**_WATCHED, **entry})
        )
    handler.on_changes([FileModifiedEvent(str(tmp_path / "a.py"))], lambda: True)
    parent.index_manager.sync_repository_index.assert_not_called()
    assert parent.request_rescan.called is recovers


@pytest.mark.parametrize(
    ("registered", "recovers"),
    [
        ({}, True),  # registered as before: Git could not be read
        (None, False),
        ({"registration_id": "new"}, False),
        ({"active": False}, False),
        ({"auto_sync": False}, False),
    ],
)
def test_an_unresolved_context_is_retried_only_while_registered(tmp_path, registered, recovers):
    handler, parent = _resolving_handler(tmp_path)
    parent.repo_resolver.resolve.return_value = None
    parent.registry.get_repository.return_value = (
        None if registered is None else SimpleNamespace(**{**_WATCHED, **registered})
    )
    handler.on_changes([FileModifiedEvent(str(tmp_path / "a.py"))], lambda: True)
    parent.index_manager.sync_repository_index.assert_not_called()
    assert parent.request_rescan.called is recovers


def test_an_unresolved_context_is_not_retried_once_the_folder_is_gone(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    handler, parent = _resolving_handler(root)
    parent.repo_resolver.resolve.return_value = None
    parent.registry.get_repository.return_value = SimpleNamespace(**_WATCHED)
    root.rmdir()
    handler.on_changes([FileDeletedEvent(str(root / "a.py"))], lambda: True)
    parent.request_rescan.assert_not_called()


class _FakeIndex:
    """Dispatcher and store in one: rows by relative path."""

    def __init__(self, root):
        self.root, self.rows = root, {}
        self.sqlite_store = self

    def index_file(self, path):
        self.rows[str(path.relative_to(self.root))] = path.read_text()

    def remove_file(self, path):
        self.rows.pop(str(path.relative_to(self.root)), None)

    def move_file(self, old, new, _hash):
        self.remove_file(old)
        self.index_file(new)

    def get_repository(self, _path):
        return {"id": 1}

    def get_all_files(self, _repository_id):
        return [{"relative_path": name} for name in self.rows]


def _file_handler(root):
    index = _FakeIndex(root)
    handler = _Handler(
        index,
        ctx=SimpleNamespace(workspace_root=root, sqlite_store=index, repo_id="r"),
    )
    handler.stop()  # the tests drain with flush()
    return handler, index


def test_file_watcher_applies_moves_and_deletes_in_order(tmp_path):
    handler, index = _file_handler(tmp_path)
    index.rows = {"a.py": "1", "b.py": "2"}
    # a -> c, then b -> a, then b.py is written again and c is deleted.
    (tmp_path / "a.py").write_text("2")
    (tmp_path / "b.py").write_text("3")
    a, b, c = (str(tmp_path / f"{name}.py") for name in "abc")
    for event in (
        FileMovedEvent(a, c),
        FileMovedEvent(b, a),
        FileCreatedEvent(b),
        FileDeletedEvent(c),
    ):
        handler.on_any_event(event)
    handler.flush()
    assert index.rows == {"a.py": "2", "b.py": "3"}


def test_file_watcher_considers_both_ends_of_a_move(tmp_path):
    handler, index = _file_handler(tmp_path)
    index.rows = {"old.py": "1"}
    (tmp_path / "saved.py").write_text("2")
    handler.on_any_event(
        FileMovedEvent(str(tmp_path / "old.py"), str(tmp_path / "build" / "old.py"))
    )
    handler.on_any_event(FileMovedEvent(str(tmp_path / "saved.py.swp"), str(tmp_path / "saved.py")))
    handler.flush()
    assert index.rows == {"saved.py": "2"}


def test_file_watcher_rescans_after_discarding_events(tmp_path, caplog):
    handler, index = _file_handler(tmp_path)
    index.rows = {"gone.py": "old", "kept.py": "old"}
    (tmp_path / "kept.py").write_text("new")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "skipped.py").write_text("x")
    for number in range(5000):
        handler.on_any_event(FileModifiedEvent(str(tmp_path / f"burst{number}.py")))
        assert len(handler._pending) <= 4096
    (tmp_path / "added.py").write_text("added")
    with caplog.at_level(logging.WARNING):
        handler.flush()
    assert index.rows == {"kept.py": "new", "added.py": "added"}
    assert "events were discarded" in caplog.text


def _overflow(handler, root):
    for number in range(5000):
        handler.on_any_event(FileModifiedEvent(str(root / f"burst{number}.py")))


def test_file_watcher_rescan_skips_ignored_files_and_links(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside.py"
    (root / "secrets").mkdir(parents=True)
    (root / ".gitignore").write_text("secrets/\n")
    (root / "secrets" / "prod.py").write_text("key")
    (root / "plain.py").write_text("x")
    outside.write_text("outside")
    (root / "link.py").symlink_to(outside)
    handler, index = _file_handler(root)
    _overflow(handler, root)
    handler.flush()
    assert index.rows == {"plain.py": "x"}


def test_file_watcher_rescan_keeps_rows_when_a_folder_is_unreadable(tmp_path, monkeypatch):
    handler, index = _file_handler(tmp_path)
    index.rows = {"away/a.py": "1"}

    def unreadable(root, onerror=None, followlinks=False):
        if onerror is not None:
            onerror(PermissionError("synthetic"))
        return iter(())

    monkeypatch.setattr("mcp_server.watcher.file_watcher.os.walk", unreadable)
    _overflow(handler, tmp_path)
    handler.flush()
    assert index.rows == {"away/a.py": "1"}


def test_file_watcher_rescan_accepts_a_folder_that_vanishes(tmp_path, monkeypatch):
    handler, index = _file_handler(tmp_path)
    index.rows = {"away/a.py": "1"}

    def vanished(root, onerror=None, followlinks=False):
        onerror(FileNotFoundError(2, "synthetic", str(tmp_path / "away")))
        return iter(())

    monkeypatch.setattr("mcp_server.watcher.file_watcher.os.walk", vanished)
    _overflow(handler, tmp_path)
    handler.flush()
    assert index.rows == {}


def test_file_watcher_rescan_keeps_rows_when_the_root_is_missing(tmp_path):
    root = tmp_path / "unmounted"
    handler, index = _file_handler(root)
    index.rows = {"a.py": "1"}
    _overflow(handler, root)
    handler.flush()
    assert index.rows == {"a.py": "1"}


@pytest.fixture
def quick_retry(monkeypatch):
    monkeypatch.setattr(_Handler, "DEBOUNCE_SECONDS", 0.01)
    monkeypatch.setattr(_Handler, "RETRY_SECONDS", 0.05, raising=False)


def test_file_watcher_rescan_is_repeated_until_the_ignore_file_is_usable(tmp_path, quick_retry):
    (tmp_path / "policy").write_text("")
    (tmp_path / ".gitignore").symlink_to(tmp_path / "policy")
    (tmp_path / "added.py").write_text("added")
    index = _FakeIndex(tmp_path)
    handler = _Handler(
        index, ctx=SimpleNamespace(workspace_root=tmp_path, sqlite_store=index, repo_id="r")
    )
    try:
        handler.on_changes_lost(1)
        time.sleep(0.2)
        assert index.rows == {}
        (tmp_path / ".gitignore").unlink()
        assert _wait(lambda: index.rows == {"added.py": "added"}, timeout=5)
    finally:
        handler.stop()


@pytest.mark.parametrize("relative", [False, True])
def test_file_watcher_events_follow_the_ignore_rules(tmp_path, monkeypatch, relative):
    root = tmp_path / "root"
    (root / "gen").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (root / ".gitignore").write_text("/gen/\n")
    if relative:
        monkeypatch.chdir(tmp_path / "elsewhere")
        root = Path("../root")
    for name in ("plain.py", "gen/made.py", "shown.py", "gen/hidden.py", "target.py"):
        (root / name).write_text(name)
    (root / "link.py").symlink_to("target.py")
    handler, index = _file_handler(root)
    # Rows from before a rule was added, or before a file became a link.
    index.rows = {"gen/shown.py": "old", "hidden.py": "old", "gen/made.py": "old", "link.py": "old"}
    for event in (
        FileModifiedEvent(str(root / "plain.py")),
        FileModifiedEvent(str(root / "gen/made.py")),
        FileModifiedEvent(str(root / "link.py")),
        FileMovedEvent(str(root / "gen/shown.py"), str(root / "shown.py")),
        FileMovedEvent(str(root / "hidden.py"), str(root / "gen/hidden.py")),
    ):
        handler.on_any_event(event)
    handler.flush()
    assert index.rows == {"plain.py": "plain.py", "shown.py": "shown.py"}


def test_file_watcher_repeats_a_batch_whose_ignore_file_was_unusable(tmp_path, quick_retry):
    (tmp_path / "nested").mkdir()
    (tmp_path / "policy").write_text("")
    (tmp_path / "nested" / ".gitignore").symlink_to(tmp_path / "policy")
    (tmp_path / "nested" / "added.py").write_text("added")
    index = _FakeIndex(tmp_path)
    handler = _Handler(
        index, ctx=SimpleNamespace(workspace_root=tmp_path, sqlite_store=index, repo_id="r")
    )
    try:
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "nested" / "added.py")))
        time.sleep(0.2)
        assert index.rows == {}
        (tmp_path / "nested" / ".gitignore").unlink()
        assert _wait(lambda: index.rows == {"nested/added.py": "added"}, timeout=5)
    finally:
        handler.stop()


def _managed_file_handler(root, monkeypatch, **kwargs):
    entry = SimpleNamespace(registration_id="r", staleness_reason=None)
    ctx = SimpleNamespace(repo_id="r", workspace_root=root, registry_entry=entry)
    manager = Mock()
    manager._resolve_ctx.return_value = ctx
    manager.registry.get_repository.return_value = entry
    monkeypatch.setattr(_Handler, "_is_managed", lambda _self: True)
    return _Handler(Mock(), ctx=ctx, index_manager=manager, **kwargs), manager, entry


@pytest.mark.parametrize("failure", [TimeoutError("writer is busy"), Mock(action="failed")])
def test_file_watcher_repeats_a_failed_sync_until_it_succeeds(
    tmp_path, monkeypatch, quick_retry, failure
):
    handler, manager, _entry = _managed_file_handler(tmp_path, monkeypatch)
    sync = manager.sync_repository_index
    sync.side_effect = [failure, failure, Mock(action="incremental_update")]
    try:
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "a.py")))
        assert _wait(lambda: sync.call_count == 3, timeout=5)
        time.sleep(0.3)
        assert sync.call_count == 3
    finally:
        handler.stop()


def test_file_watcher_does_not_retry_into_a_build_or_a_failed_generation(
    tmp_path, monkeypatch, quick_retry
):
    handler, manager, entry = _managed_file_handler(tmp_path, monkeypatch)
    sync = manager.sync_repository_index

    def fail(*_args, **_kwargs):
        entry.staleness_reason = "partial_index_failure"
        return Mock(action="failed")

    sync.side_effect = fail
    try:
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "a.py")))
        assert _wait(lambda: sync.call_count == 1, timeout=5)
        time.sleep(0.4)
        assert sync.call_count == 1
        sync.side_effect = [Mock(action="up_to_date")]
        entry.staleness_reason = None
        assert _wait(lambda: sync.call_count == 2, timeout=5)
    finally:
        handler.stop()


def test_file_watcher_keeps_its_retry_when_a_sync_is_refused(tmp_path, monkeypatch, quick_retry):
    handler, manager, _entry = _managed_file_handler(tmp_path, monkeypatch)
    sync = manager.sync_repository_index
    refused = IndexSyncResult(action="refused", commit="", code="stale_commit")
    sync.side_effect = [TimeoutError("writer is busy"), refused, refused, Mock(action="up_to_date")]
    try:
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "a.py")))
        assert _wait(lambda: sync.call_count == 4, timeout=5)
        time.sleep(0.3)
        assert sync.call_count == 4
    finally:
        handler.stop()


def test_file_watcher_does_not_retry_an_ordinary_refusal(tmp_path, monkeypatch, quick_retry):
    handler, manager, _entry = _managed_file_handler(tmp_path, monkeypatch)
    sync = manager.sync_repository_index
    sync.return_value = IndexSyncResult(action="refused", commit="", code="stale_commit")
    try:
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "a.py")))
        assert _wait(lambda: sync.call_count == 1, timeout=5)
        time.sleep(0.3)
        assert sync.call_count == 1
    finally:
        handler.stop()


@pytest.mark.parametrize("registered", [True, False])
def test_file_watcher_retries_an_unresolved_context_only_while_registered(
    tmp_path, monkeypatch, quick_retry, registered
):
    handler, manager, _entry = _managed_file_handler(tmp_path, monkeypatch)
    context = manager._resolve_ctx.return_value
    resolve = manager._resolve_ctx
    resolve.side_effect = [None, None, context]
    if not registered:
        manager.registry.get_repository.return_value = None
    sync = manager.sync_repository_index
    sync.return_value = Mock(action="up_to_date")
    try:
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "a.py")))
        assert _wait(lambda: resolve.call_count == (3 if registered else 1), timeout=5)
        time.sleep(0.3)
        assert resolve.call_count == (3 if registered else 1)
        assert sync.call_count == int(registered)
    finally:
        handler.stop()


def test_file_watcher_clears_every_cached_result_after_discarding_events(tmp_path, monkeypatch):
    cache = Mock(clear_all=AsyncMock(), invalidate_file_queries=AsyncMock(return_value=0))
    handler, manager, _entry = _managed_file_handler(tmp_path, monkeypatch, query_cache=cache)
    handler.stop()
    manager.sync_repository_index.return_value = Mock(action="incremental_update")
    handler.on_any_event(FileModifiedEvent(str(tmp_path / "a.py")))
    handler.flush()
    cache.clear_all.assert_not_called()
    _overflow(handler, tmp_path)
    handler.flush()
    cache.clear_all.assert_awaited_once_with()


def test_file_watcher_clears_the_cache_after_an_overflow_that_was_already_synced(
    tmp_path, monkeypatch
):
    """Another process may have indexed the discarded changes first."""
    cache = Mock(clear_all=AsyncMock(), invalidate_file_queries=AsyncMock(return_value=0))
    handler, manager, _entry = _managed_file_handler(tmp_path, monkeypatch, query_cache=cache)
    handler.stop()
    manager.sync_repository_index.return_value = Mock(action="up_to_date")
    _overflow(handler, tmp_path)
    handler.flush()
    handler.on_any_event(FileModifiedEvent(str(tmp_path / "a.py")))
    handler.flush()
    cache.clear_all.assert_awaited_once_with()


@pytest.mark.parametrize("lost", ["overflow", "failure"])
@pytest.mark.parametrize("action", ["incremental_update", "up_to_date"])
def test_file_watcher_clears_the_cache_with_the_sync_that_covers_a_lost_batch(
    tmp_path, monkeypatch, lost, action
):
    """That sync may belong to a later event, or find that another process was first."""
    cache = Mock(clear_all=AsyncMock(), invalidate_file_queries=AsyncMock(return_value=0))
    handler, manager, _entry = _managed_file_handler(tmp_path, monkeypatch, query_cache=cache)
    handler.stop()
    sync = manager.sync_repository_index
    sync.side_effect = [TimeoutError("writer is busy"), Mock(action=action), Mock(action=action)]
    if lost == "overflow":
        _overflow(handler, tmp_path)
    else:
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "a.py")))
    handler.flush()
    cache.clear_all.assert_not_called()
    for _ in range(2):
        handler.on_any_event(FileModifiedEvent(str(tmp_path / "b.py")))
        handler.flush()
    cache.clear_all.assert_awaited_once_with()


# ---------------------------------------------------------------------------
# Recovery worker
# ---------------------------------------------------------------------------


def _sweeper(root, clock, **kwargs):
    store = Mock()
    store.get_repository.return_value = {"id": 1}
    store.get_all_files.return_value = []
    store.get_grammar_degradation.return_value = None
    store.get_retained_relative_paths.return_value = []
    return WatcherSweeper(None, lambda: {"repo": root}, store, clock=clock, **kwargs)


def test_requested_rescan_runs_long_before_the_interval(tmp_path):
    (tmp_path / "missed.py").write_text("x = 1\n")
    found = threading.Event()
    sweeper = _sweeper(tmp_path, time.monotonic, on_missed_create=lambda _r, _p: found.set())
    sweeper.start()
    try:
        assert not found.wait(0.3)
        sweeper.request_rescan("repo")
        assert found.wait(5)
    finally:
        sweeper.stop()
    assert not sweeper._thread.is_alive()


def test_rescan_stays_open_until_a_dirty_repository_is_clean(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid")):
        subprocess.run(["git", "config", key, value], cwd=tmp_path, check=True)
    source = tmp_path / "source.py"
    source.write_text("value = 1\n")
    _commit(tmp_path, "baseline")
    source.write_text("value = 2\n")
    now, repaired = [0.0], []
    cooldown = sweeper_module.RESCAN_COOLDOWN_SECONDS
    sweeper = _sweeper(
        tmp_path, lambda: now[0], on_repository_drift=lambda r: repaired.append(r) or True
    )
    sweeper.request_rescan("repo")
    sweeper._run_due_rescans(now[0])
    assert sweeper._rescans == {"repo": (cooldown, cooldown * 2)}
    now[0] = cooldown
    sweeper._run_due_rescans(now[0])
    assert sweeper._rescans == {"repo": (cooldown * 3, cooldown * 4)}
    assert repaired == []

    _commit(tmp_path, "clean again")
    now[0] = cooldown * 3
    sweeper._run_due_rescans(now[0])
    assert repaired == ["repo"]
    assert sweeper._rescans == {}


def test_new_requests_do_not_defeat_the_retry_backoff(tmp_path):
    """Sustained overflow in a repository that cannot be compared yet."""
    now = [0.0]
    cooldown = sweeper_module.RESCAN_COOLDOWN_SECONDS
    sweeper = _sweeper(tmp_path, lambda: now[0])
    # Never settles, and more events are discarded during every attempt.
    sweeper.sweep_once = Mock(side_effect=lambda _only: sweeper.request_rescan("repo"))
    sweeper.request_rescan("repo")
    attempts = []
    while now[0] <= cooldown * 15:
        before = sweeper.sweep_once.call_count
        sweeper._run_due_rescans(now[0])
        if sweeper.sweep_once.call_count > before:
            attempts.append(now[0] / cooldown)
        sweeper.request_rescan("repo")
        now[0] += cooldown / 2
    assert attempts == [0, 1, 3, 7, 15]


def test_failing_repair_waits_for_one_backoff_only(tmp_path):
    now, repairs = [0.0], []
    cooldown = sweeper_module.RESCAN_COOLDOWN_SECONDS
    (tmp_path / "missed.py").write_text("x = 1\n")
    sweeper = _sweeper(
        tmp_path,
        lambda: now[0],
        on_repository_drift=lambda _repo: repairs.append(now[0] / cooldown) or False,
    )
    sweeper.request_rescan("repo")
    while now[0] <= cooldown * 63:
        sweeper._run_due_rescans(now[0])
        now[0] += cooldown
    assert repairs == [0, 1, 3, 7, 15, 31, 63]
    assert sweeper.sweep_once() == []  # Full sweeps still skip.


def test_request_during_a_successful_rescan_is_kept(tmp_path):
    now = [0.0]
    cooldown = sweeper_module.RESCAN_COOLDOWN_SECONDS
    sweeper = _sweeper(tmp_path, lambda: now[0])
    sweep = sweeper.sweep_once

    def overflow_then_sweep(only):
        sweeper.request_rescan("repo")
        return sweep(only)

    sweeper.sweep_once = overflow_then_sweep
    sweeper.request_rescan("repo")
    sweeper._run_due_rescans(now[0])
    assert sweeper._rescans == {"repo": (cooldown, cooldown)}


def test_one_failing_repository_does_not_hold_back_another(tmp_path):
    now, compared = [0.0], []
    cooldown = sweeper_module.RESCAN_COOLDOWN_SECONDS
    sweeper = _sweeper(tmp_path, lambda: now[0])
    sweeper._repo_roots_provider = lambda: {"broken": tmp_path, "healthy": tmp_path}
    store = sweeper._store

    def store_for(repo_id):
        compared.append(repo_id)
        if repo_id == "broken":
            raise OSError("synthetic")
        return store

    sweeper._store_provider = store_for
    sweeper.request_rescan("broken")
    sweeper.request_rescan("healthy")
    sweeper._run_due_rescans(now[0])
    assert compared == ["broken", "healthy"]
    assert sweeper._rescans == {"broken": (cooldown, cooldown * 2)}


def test_full_sweep_reaches_every_repository_and_still_reports_the_error(tmp_path):
    compared = []
    sweeper = _sweeper(tmp_path, lambda: 0.0)
    sweeper._repo_roots_provider = lambda: {"broken": tmp_path, "healthy": tmp_path}
    store = sweeper._store

    def store_for(repo_id):
        compared.append(repo_id)
        if repo_id == "broken":
            raise OSError("synthetic")
        return store

    sweeper._store_provider = store_for
    with pytest.raises(OSError):
        sweeper.sweep_once()
    assert compared == ["broken", "healthy"]


def test_no_repair_begins_after_stop_was_requested(tmp_path):
    (tmp_path / "missed.py").write_text("x = 1\n")
    repaired = []
    sweeper = _sweeper(
        tmp_path,
        lambda: 0.0,
        on_repository_drift=lambda repo: repaired.append(repo) or True,
        # Stop arrives while the last folder is being read.
        admission_reason=lambda *_args: sweeper._stop_event.set(),
    )
    sweeper.sweep_once()
    assert repaired == []


def test_no_further_file_is_repaired_after_stop_was_requested(tmp_path):
    for name in ("first.py", "second.py"):
        (tmp_path / name).write_text(f"{name[:-3]} = 1\n")
    repaired = []
    sweeper = _sweeper(
        tmp_path,
        lambda: 0.0,
        on_missed_create=lambda _repo, path: repaired.append(path) or sweeper._stop_event.set(),
    )
    sweeper.sweep_once()
    assert repaired == ["first.py"]
    sweeper._stop_event.clear()
    sweeper.sweep_once()  # the rest was not recorded as repaired
    assert len(repaired) == 2


def test_stop_ends_a_repair_that_waits_for_the_writer_lock(tmp_path, caplog):
    (tmp_path / "missed.py").write_text("x = 1\n")
    waiting, release, repaired = threading.Event(), threading.Event(), []
    holding = threading.Event()

    def build():
        with lock_registry.acquire("repo", repo_path=tmp_path):
            holding.set()
            release.wait(20)

    def repair(_repo_id):
        waiting.set()
        with lock_registry.acquire("repo", repo_path=tmp_path):
            repaired.append(_repo_id)
        return True

    builder = threading.Thread(target=build)
    sweeper = _sweeper(tmp_path, time.monotonic, on_repository_drift=repair)
    stopper = threading.Thread(target=sweeper.stop)
    builder.start()
    try:
        assert holding.wait(5)
        sweeper.start()
        sweeper.request_rescan("repo")
        assert waiting.wait(5)
        stopper.start()
        stopper.join(5)
        ended = not stopper.is_alive()
    finally:
        release.set()
        builder.join()
        if stopper.ident is not None:
            stopper.join()
    assert ended
    assert repaired == []
    assert "sweep error" not in caplog.text


def test_no_repository_is_opened_after_stop_was_requested(tmp_path):
    compared = []
    sweeper = _sweeper(tmp_path, lambda: 0.0)
    sweeper._repo_roots_provider = lambda: {"first": tmp_path, "second": tmp_path}
    store = sweeper._store

    def store_for(repo_id):
        compared.append(repo_id)
        sweeper._stop_event.set()
        return store

    sweeper._store_provider = store_for
    sweeper.sweep_once()
    assert compared == ["first"]


@pytest.mark.parametrize("stopping", [True, False])
def test_no_commit_is_indexed_after_stop_was_requested(tmp_path, stopping):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid")):
        subprocess.run(["git", "config", key, value], cwd=tmp_path, check=True)
    (tmp_path / "notes.py").write_text("x = 1\n")
    _commit(tmp_path, "baseline")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    current = []

    def skip_file(*_args):
        if stopping:  # stop arrives while the last folder is being read
            sweeper._stop_event.set()
        return "not stored"

    sweeper = _sweeper(
        tmp_path,
        lambda: 0.0,
        admission_reason=skip_file,
        on_rows_current=lambda repo, commit: current.append((repo, commit)) or True,
    )
    sweeper.sweep_once()
    assert current == ([] if stopping else [("repo", head)])


def test_a_failed_repair_keeps_the_rescan_open(tmp_path):
    (tmp_path / "missed.py").write_text("x = 1\n")
    cooldown = sweeper_module.RESCAN_COOLDOWN_SECONDS
    sweeper = _sweeper(tmp_path, lambda: 0.0, on_repository_drift=lambda _repo: False)
    sweeper.request_rescan("repo")
    sweeper._run_due_rescans(0.0)
    assert sweeper._rescans == {"repo": (cooldown, cooldown * 2)}


def test_cooldown_runs_from_the_end_of_a_slow_rescan(tmp_path):
    now = [0.0]
    cooldown = sweeper_module.RESCAN_COOLDOWN_SECONDS
    sweeper = _sweeper(tmp_path, lambda: now[0])
    sweep = sweeper.sweep_once

    def slow_sweep(only):
        sweeper.request_rescan("repo")
        now[0] += cooldown * 4
        return sweep(only)

    sweeper.sweep_once = slow_sweep
    sweeper.request_rescan("repo")
    sweeper._run_due_rescans(now[0])
    assert sweeper._rescans == {"repo": (cooldown * 5, cooldown)}


def test_full_sweeps_keep_a_whole_interval_between_them(tmp_path):
    now, waits = [0.0], []
    sweeper = _sweeper(tmp_path, lambda: now[0], interval_minutes=1)

    def wait(timeout):
        assert len(waits) < 3, "a sweep did not run when it was due"
        waits.append(timeout)
        now[0] += timeout

    def slow_sweep():
        now[0] += 300
        if len(waits) >= 3:
            sweeper._stop_event.set()

    sweeper._wake = Mock(wait=wait)
    sweeper.sweep_once = slow_sweep
    sweeper._loop()
    assert waits == [60, 60, 60]


def test_rescan_requests_collapse_and_unregistered_repositories_are_dropped(tmp_path):
    now = [100.0]
    sweeper = _sweeper(tmp_path, lambda: now[0])
    sweeper.sweep_once = Mock(wraps=sweeper.sweep_once)
    repo_only = call(frozenset({"repo"}))
    for _ in range(50):
        sweeper.request_rescan("repo")
        sweeper.request_rescan("unregistered")
    sweeper._run_due_rescans(now[0])
    assert sweeper.sweep_once.call_args_list.count(repo_only) == 1
    assert sweeper._rescans == {}
    # Sustained overflow is paced, not dropped.
    sweeper.request_rescan("repo")
    sweeper._run_due_rescans(now[0])
    assert sweeper.sweep_once.call_args_list.count(repo_only) == 1
    now[0] += sweeper_module.RESCAN_COOLDOWN_SECONDS
    sweeper._run_due_rescans(now[0])
    assert sweeper.sweep_once.call_args_list.count(repo_only) == 2
