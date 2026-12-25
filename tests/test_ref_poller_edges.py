"""Tests for ref-poller edge cases: detached HEAD, force-push, branch-rename."""

import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from mcp_server.watcher.ref_poller import RefPoller


def _make_registry(repos):
    registry = MagicMock()
    registry.list_all.return_value = repos
    return registry


def _make_repo(
    repo_id="repo1", path="/tmp/fake_repo", tracked_branch="main", last_indexed_commit="abc123"
):
    return SimpleNamespace(
        registration_id="snapshot",
        repository_id=repo_id,
        path=path,
        tracked_branch=tracked_branch,
        last_indexed_commit=last_indexed_commit,
    )


def _make_poller(repos, git_index_manager=None):
    registry = _make_registry(repos)
    if git_index_manager is None:
        git_index_manager = MagicMock()
    poller = RefPoller(
        registry=registry,
        git_index_manager=git_index_manager,
        dispatcher=MagicMock(),
        repo_resolver=MagicMock(),
        interval_seconds=60,
    )
    return poller, git_index_manager


class TestDetachedHead:
    def test_detached_head_does_not_enqueue_full_rescan(self):
        """Detached HEAD is a non-mutating poll outcome."""
        repo = _make_repo()
        poller, gim = _make_poller([repo])

        # Record prior attached state, then simulate detached
        poller._last_branch_state["repo1"] = "attached"

        with patch.object(poller, "_read_ref", return_value=None):
            poller._poll_one(repo)

        gim.enqueue_full_rescan.assert_not_called()
        gim.sync_repository_index.assert_not_called()

    def test_detached_head_no_rescan_if_was_already_detached(self):
        """Repeated detached state should not fire enqueue_full_rescan again."""
        repo = _make_repo()
        poller, gim = _make_poller([repo])

        poller._last_branch_state["repo1"] = "detached"

        with patch.object(poller, "_read_ref", return_value=None):
            poller._poll_one(repo)

        gim.enqueue_full_rescan.assert_not_called()

    def test_first_poll_with_detached_head_skips_mutation(self):
        """No prior state + detached HEAD skips mutation."""
        repo = _make_repo()
        poller, gim = _make_poller([repo])
        # No entry in _last_branch_state

        with patch.object(poller, "_read_ref", return_value=None):
            poller._poll_one(repo)

        gim.enqueue_full_rescan.assert_not_called()
        gim.sync_repository_index.assert_not_called()


class TestForcePush:
    def test_force_push_fires_enqueue_full_rescan(self):
        """Non-ancestor tip SHA triggers enqueue_full_rescan instead of sync."""
        repo = _make_repo(last_indexed_commit="old_sha")
        poller, gim = _make_poller([repo])

        new_tip = "new_sha"

        def fake_run(cmd, **kwargs):
            result = MagicMock()
            result.returncode = 1  # not an ancestor
            return result

        with (
            patch.object(poller, "_current_branch", return_value="main"),
            patch.object(poller, "_read_ref", return_value=new_tip),
            patch("subprocess.run", side_effect=fake_run),
        ):
            poller._poll_one(repo)

        gim.enqueue_full_rescan.assert_called_once_with(
            "repo1", expected_registration_id="snapshot", require_auto_sync=True
        )
        gim.sync_repository_index.assert_not_called()

    def test_normal_advance_calls_sync(self):
        """Ancestor relationship (normal fast-forward) calls sync_repository_index."""
        repo = _make_repo(last_indexed_commit="old_sha")
        poller, gim = _make_poller([repo])

        new_tip = "new_sha"

        def fake_run(cmd, **kwargs):
            result = MagicMock()
            result.returncode = 0  # is an ancestor (normal advance)
            return result

        with (
            patch.object(poller, "_current_branch", return_value="main"),
            patch.object(poller, "_read_ref", return_value=new_tip),
            patch("subprocess.run", side_effect=fake_run),
        ):
            poller._poll_one(repo)

        gim.sync_repository_index.assert_called_once_with(
            "repo1", expected_registration_id="snapshot", require_auto_sync=True
        )
        gim.enqueue_full_rescan.assert_not_called()

    def test_no_action_when_tip_unchanged(self):
        """Same SHA as last_indexed_commit → no calls."""
        repo = _make_repo(last_indexed_commit="abc123")
        poller, gim = _make_poller([repo])

        with (
            patch.object(poller, "_current_branch", return_value="main"),
            patch.object(poller, "_read_ref", return_value="abc123"),
            patch("subprocess.run") as mock_run,
        ):
            poller._poll_one(repo)

        gim.sync_repository_index.assert_not_called()
        gim.enqueue_full_rescan.assert_not_called()
        mock_run.assert_not_called()


class TestBranchRename:
    def test_branch_renamed_skips_mutation(self):
        """When tracked branch ref disappears, poller does not mutate."""
        repo = _make_repo(tracked_branch="main", last_indexed_commit="abc123")
        poller, gim = _make_poller([repo])
        poller._last_branch_state["repo1"] = "attached"

        # main ref returns None (branch disappeared), fallbacks also None
        with (
            patch.object(poller, "_current_branch", return_value="main"),
            patch.object(poller, "_read_ref", return_value=None),
        ):
            poller._poll_one(repo)

        gim.enqueue_full_rescan.assert_not_called()
        gim.sync_repository_index.assert_not_called()


class TestSemanticRetry:
    """Unfinished semantic work of an unchanged tip is retried a few times."""

    def _polling(self, monkeypatch, action="up_to_date"):
        from mcp_server.watcher import ref_poller as module

        now, retries = [1000.0], []
        repo = _make_repo()
        repo.last_indexed_commit = "tip-1"
        poller, gim = _make_poller([repo])
        poller._current_branch = lambda _path: "main"
        poller._read_ref = lambda _path, _branch: repo.last_indexed_commit
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        gim.semantic_retry_wanted.return_value = True

        def sync(*_args, **kwargs):
            assert kwargs["require_auto_sync"] and kwargs["retry_semantics"]
            retries.append(now[0])
            return SimpleNamespace(action=action, semantic_incomplete={"stage": "embedding"})

        gim.sync_repository_index.side_effect = sync

        def poll(seconds):
            retries.clear()
            start = now[0]
            for _ in range(int(seconds // 30)):
                poller._poll_one(repo)
                now[0] += 30
            return [when - start for when in retries]

        return poll, repo, gim

    def test_a_dead_model_server_is_tried_five_times_per_commit(self, monkeypatch):
        poll, repo, _gim = self._polling(monkeypatch)
        assert poll(3 * 24 * 3600) == [300, 1200, 4800, 19200, 62400]
        repo.last_indexed_commit = "tip-2"
        assert poll(600) == [300]

    def test_a_retry_that_raises_counts_too(self, monkeypatch):
        poll, _repo, gim = self._polling(monkeypatch)
        gim.sync_repository_index.side_effect = RuntimeError("synthetic")
        poll(300)
        with pytest.raises(RuntimeError):
            poll(30)
        poll(600)
        assert gim.sync_repository_index.call_count == 1

    def test_waiting_in_vain_for_another_writer_is_not_counted(self, monkeypatch):
        poll, repo, gim = self._polling(monkeypatch)
        retry = gim.sync_repository_index.side_effect
        gim.sync_repository_index.side_effect = TimeoutError("Index writer busy")
        poll(300)
        with pytest.raises(TimeoutError):
            poll(30)
        gim.sync_repository_index.side_effect = retry
        assert len(poll(3 * 24 * 3600)) == 5

    def test_a_refused_retry_is_not_counted(self, monkeypatch):
        poll, *_ = self._polling(monkeypatch, action="refused")
        assert poll(1500) == [300, 600, 900, 1200]

    def test_another_server_that_builds_does_not_restart_the_count(self, monkeypatch):
        """While it builds, the registry says that nothing can be retried."""
        poll, _repo, gim = self._polling(monkeypatch)
        building = iter([False, False, True] * 5000)  # True: just when a retry is due.
        gim.semantic_retry_wanted.side_effect = lambda _repo: not next(building)
        assert len(poll(3 * 24 * 3600)) == 5

    def test_finished_semantic_work_is_left_alone(self, monkeypatch):
        poll, _repo, gim = self._polling(monkeypatch)
        poll(300)
        gim.semantic_retry_wanted.return_value = False
        assert poll(24 * 3600) == []


class TestFailedBuildBackoff:
    """A failed generation is rebuilt in full by every retry (Code-Index-MCP#145)."""

    BROKEN = "partial_index_failure"

    def _polling(self, monkeypatch, *, ancestor=True, action="failed", breaks=True):
        from mcp_server.watcher import ref_poller as module

        now, tips, attempts = [1000.0], ["tip-1"], []
        repo = _make_repo()
        repo.staleness_reason = None
        poller, gim = _make_poller([repo])
        poller._interval = 30
        poller._registry.get_repository.side_effect = lambda _repo_id: repo
        poller._current_branch = lambda _path: "main"
        poller._read_ref = lambda _path, _branch: tips[0]
        poller._is_ancestor = lambda *_args: ancestor
        # Not raising: without a clock the poller has no backoff, and must fail on that.
        clock = SimpleNamespace(monotonic=lambda: now[0])
        monkeypatch.setattr(module, "time", clock, raising=False)

        def build(*_args, **_kwargs):
            attempts.append(now[0])
            if breaks:
                repo.staleness_reason = self.BROKEN
            return SimpleNamespace(action=action)

        gim.sync_repository_index.side_effect = build
        gim.enqueue_full_rescan.side_effect = build

        def poll(seconds):
            attempts.clear()
            for _ in range(int(seconds // 30)):
                poller._poll_one(repo)
                now[0] += 30
            return list(attempts)

        return poll, repo, tips, gim

    @pytest.mark.parametrize("ancestor", [True, False])
    def test_failing_build_backs_off_to_a_bounded_wait(self, monkeypatch, ancestor):
        poll, *_ = self._polling(monkeypatch, ancestor=ancestor)
        attempts = poll(4 * 3600)
        gaps = [later - earlier for earlier, later in zip(attempts, attempts[1:])]
        assert gaps[:6] == [60, 120, 240, 480, 960, 1800]
        assert set(gaps[6:]) == {1800}

    def test_a_build_that_raises_backs_off_too(self, monkeypatch):
        poll, repo, _tips, gim = self._polling(monkeypatch)
        repo.staleness_reason = self.BROKEN
        gim.sync_repository_index.side_effect = RuntimeError("synthetic")
        with pytest.raises(RuntimeError):
            poll(30)
        poll(30)
        assert gim.sync_repository_index.call_count == 1

    def test_a_build_by_another_process_does_not_end_the_wait(self, monkeypatch):
        poll, repo, _tips, _gim = self._polling(monkeypatch)
        assert len(poll(300)) == 3  # at 0, 60 and 180 s; the next try is due at 420 s
        repo.staleness_reason = "index_publication_pending"
        assert poll(60) == []
        repo.staleness_reason = self.BROKEN  # that build failed as well
        assert poll(60) == []
        assert len(poll(30)) == 1

    def test_a_new_tip_is_built_on_the_next_poll(self, monkeypatch):
        poll, _repo, tips, _gim = self._polling(monkeypatch)
        poll(3600)
        tips[0] = "tip-2"
        assert len(poll(30)) == 1

    def test_a_repaired_generation_ends_the_wait(self, monkeypatch):
        poll, repo, tips, _gim = self._polling(monkeypatch)
        poll(3600)
        repo.staleness_reason, repo.last_indexed_commit = None, tips[0]
        assert poll(30) == []
        # The same tip fails again later: the delay starts over.
        repo.last_indexed_commit = "older"
        attempts = poll(300)
        assert attempts[1] - attempts[0] == 60

    @pytest.mark.parametrize("action", ["failed", "refused"])
    def test_a_sync_that_started_no_build_is_retried_on_every_poll(self, monkeypatch, action):
        poll, *_ = self._polling(monkeypatch, action=action, breaks=False)
        assert len(poll(300)) == 10
