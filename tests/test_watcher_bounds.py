"""Watcher event delivery stays bounded and loses nothing (Consiliency/Code-Index-MCP#160)."""

import logging
import random
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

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
from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.storage.store_registry import StoreRegistry
from mcp_server.watcher import sweeper as sweeper_module
from mcp_server.watcher.file_watcher import _Handler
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
        real_sync = self.manager.sync_repository_index

        def stalled_sync(*args, **kwargs):
            self.syncs += 1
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
