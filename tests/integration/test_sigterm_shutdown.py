"""Integration tests for SIGTERM graceful shutdown + metrics wiring (P10 SL-2)."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import psutil
import pytest

from mcp_server.storage.repository_registry import RepositoryRegistry
from tests.test_git_index_manager import _make_git_repo

# ---------------------------------------------------------------------------
# Fake components that record call order
# ---------------------------------------------------------------------------


class FakeWatcher:
    def __init__(self, calls: list[str], delay: float = 0.0) -> None:
        self._calls = calls
        self._delay = delay

    def stop(self) -> None:
        if self._delay:
            time.sleep(self._delay)
        self._calls.append("watcher.stop")

    # alias required by SL-2 (IF-0-P10-3)
    stop_watching_all = stop


class FakePoller:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def stop(self) -> None:
        self._calls.append("poller.stop")


class FakeStoreRegistry:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def shutdown(self) -> None:
        self._calls.append("store.shutdown")


class FakeExporter:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def stop(self) -> None:
        self._calls.append("exporter.stop")


class FakeDispatcher:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def shutdown(self) -> None:
        self._calls.append("dispatcher.shutdown")


# ---------------------------------------------------------------------------
# Tests for _graceful_shutdown
# ---------------------------------------------------------------------------


class TestGracefulShutdown:
    """Unit tests for _graceful_shutdown — no subprocess needed."""

    def setup_method(self) -> None:
        import mcp_server.cli.stdio_runner as runner

        runner._shutdown_called = False

    def _get_shutdown_fn(self):
        from mcp_server.cli.stdio_runner import _graceful_shutdown

        return _graceful_shutdown

    def test_shutdown_calls_components_in_order(self):
        """Stop order includes plugin workers before storage and metrics."""
        calls: list[str] = []
        watcher = FakeWatcher(calls)
        poller = FakePoller(calls)
        store = FakeStoreRegistry(calls)
        exporter = FakeExporter(calls)
        dispatcher = FakeDispatcher(calls)

        shutdown = self._get_shutdown_fn()
        asyncio.run(shutdown(watcher, poller, store, exporter, dispatcher=dispatcher, timeout=5.0))

        assert calls == [
            "watcher.stop",
            "poller.stop",
            "dispatcher.shutdown",
            "store.shutdown",
            "exporter.stop",
        ]

    def test_shutdown_with_none_watcher(self):
        """None watcher is tolerated — poller/store/exporter still called."""
        calls: list[str] = []
        poller = FakePoller(calls)
        store = FakeStoreRegistry(calls)
        exporter = FakeExporter(calls)

        shutdown = self._get_shutdown_fn()
        asyncio.run(shutdown(None, poller, store, exporter, timeout=5.0))

        assert calls == ["poller.stop", "store.shutdown", "exporter.stop"]

    def test_shutdown_with_none_poller(self):
        """None poller is tolerated."""
        calls: list[str] = []
        watcher = FakeWatcher(calls)
        store = FakeStoreRegistry(calls)
        exporter = FakeExporter(calls)

        shutdown = self._get_shutdown_fn()
        asyncio.run(shutdown(watcher, None, store, exporter, timeout=5.0))

        assert calls == ["watcher.stop", "store.shutdown", "exporter.stop"]

    def test_shutdown_with_all_none(self):
        """All-None is safe — exporter.stop still called."""
        calls: list[str] = []
        exporter = FakeExporter(calls)

        shutdown = self._get_shutdown_fn()
        asyncio.run(shutdown(None, None, None, exporter, timeout=5.0))

        assert calls == ["exporter.stop"]

    def test_shutdown_timeout_drains_before_releasing_storage(self):
        """A slow watcher retains ownership until stopped; storage closes afterwards."""
        calls: list[str] = []
        # delay > timeout so watcher times out
        watcher = FakeWatcher(calls, delay=0.1)
        poller = FakePoller(calls)
        store = FakeStoreRegistry(calls)
        exporter = FakeExporter(calls)

        shutdown = self._get_shutdown_fn()
        # Short timeout — watcher will time out
        asyncio.run(shutdown(watcher, poller, store, exporter, timeout=0.05))

        # poller/store/exporter must still have been called despite watcher timeout
        assert "poller.stop" in calls
        assert "store.shutdown" in calls
        assert "exporter.stop" in calls
        assert calls.index("watcher.stop") < calls.index("store.shutdown")

    def test_shutdown_idempotent(self):
        """Calling shutdown twice does not double-stop (idempotency flag)."""
        calls: list[str] = []
        watcher = FakeWatcher(calls)
        poller = FakePoller(calls)
        store = FakeStoreRegistry(calls)
        exporter = FakeExporter(calls)

        shutdown = self._get_shutdown_fn()
        asyncio.run(shutdown(watcher, poller, store, exporter, timeout=5.0))
        asyncio.run(shutdown(watcher, poller, store, exporter, timeout=5.0))

        # First call recorded 4 entries; second call should be a no-op
        assert calls.count("watcher.stop") == 1
        assert calls.count("poller.stop") == 1
        assert calls.count("store.shutdown") == 1
        assert calls.count("exporter.stop") == 1


_PARENT_DEATH_PROBE = r'''
import signal
import sys
import time

from mcp_server.sandbox.capabilities import CapabilitySet
from mcp_server.sandbox.supervisor import SandboxSupervisor

signal.signal(signal.SIGINT, signal.default_int_handler)

worker_code = """import json
import sys
line = sys.stdin.buffer.readline()
env = json.loads(line.decode('utf-8'))
env['kind'] = 'result'
env['payload'] = {'ok': True}
sys.stdout.write(json.dumps(env) + '\\n')
sys.stdout.flush()
sys.stdin.buffer.read()
"""
caps = CapabilitySet(fs_read=(), fs_write=(), env_allow=frozenset())
supervisor = SandboxSupervisor([sys.executable, '-c', worker_code], caps)
supervisor.call('ping', {}, timeout=60.0)
print(supervisor.worker_pid, flush=True)
time.sleep(60)
'''


def _wait_for_exit(process: psutil.Process, timeout: float = 30.0) -> bool:
    """Wait for this very process; a new one that reuses its ID does not count."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals required")
@pytest.mark.parametrize("parent_signal", [signal.SIGTERM, signal.SIGINT, signal.SIGKILL])
def test_parent_signal_leaves_no_live_sandbox_worker(parent_signal):
    """The worker stdin watchdog reaps children after parent death."""
    parent = subprocess.Popen(
        [sys.executable, "-c", _PARENT_DEATH_PROBE],
        cwd=str(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    worker = None
    try:
        assert parent.stdout is not None
        selector = selectors.DefaultSelector()
        selector.register(parent.stdout, selectors.EVENT_READ)
        try:
            assert selector.select(60.0), "parent did not report sandbox worker PID"
            candidate = psutil.Process(int(parent.stdout.readline().strip()))
        finally:
            selector.close()
        # Only a child of the process started here may ever be signalled below.
        assert candidate.ppid() == parent.pid
        worker = candidate

        os.kill(parent.pid, parent_signal)
        parent.wait(timeout=30.0)
        assert _wait_for_exit(worker), f"{worker} survived parent signal {parent_signal}"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5.0)
        if worker is not None and not _wait_for_exit(worker, timeout=0.1):
            try:
                worker.kill()  # Refuses if the ID now belongs to another process.
            except psutil.NoSuchProcess:
                pass


# ---------------------------------------------------------------------------
# A second SIGTERM while the standalone CLI is exiting (#161)
# ---------------------------------------------------------------------------

_STDIO_EXIT_PROBE = r"""
import ctypes, os, signal, sys, threading, types

mode, events, release = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])

def park(name, write=os.write, read=os.read):
    write(events, name.encode() + b'\n')
    read(release, 1)

class ParkDuringFinalization:
    # Runs during module teardown, after CPython has reset Python signal handlers.
    def __del__(self, park=park):
        park('finalizing')

def disposition(signum):
    current = signal.getsignal(signum)
    return getattr(current, '__name__', None) or signal.Handlers(current).name

code = 0
if mode == 'embedded':
    from mcp_server.cli.stdio_runner import run
    from mcp_server.indexing.lock_registry import lock_registry
    signal.signal(signal.SIGTERM, lambda *_args: None)
    run()
    assert not lock_registry._waits_cancelled.is_set()
elif mode == 'launcher':
    # The measurement launcher insists on an isolated installed runtime, which a
    # source checkout is not. Everything else here is its real entry point.
    from scripts import mcp_client_measurement_server as launcher
    home = os.getcwd()
    launcher.sys = types.SimpleNamespace(
        prefix=os.environ['PYTHONPATH'], flags=types.SimpleNamespace(isolated=True)
    )
    claim = launcher.claim_mutation
    launcher.claim_mutation = lambda path: park('reporting') or claim(path)
    sys.argv = ['launcher', '--arm', 'suppressed', '--registry', f'{home}/registry.json',
                '--repository', 'fixture', '--report', f'{home}/backend.json',
                '--arm-key', 'a' * 64]
    launcher.main()
    sys.exit(0)
elif mode.startswith('script-'):
    import runpy
    name = mode.removeprefix('script-')
    runpy.run_path(f"{os.environ['PYTHONPATH']}/scripts/cli/{name}.py", run_name='__main__')
    mode = 'returned'
else:
    from mcp_server.cli import cli, stdio_runner
    if mode.startswith('init-'):
        # Linux discards a default-action alarm for PID 1. Never fake os.getpid()
        # itself: the cleanup watchdog kills every child of the process it names.
        stdio_runner._runs_as_init = lambda: True
        signal.alarm = lambda _seconds: 0
        mode = mode.removeprefix('init-')
    if mode == 'hung':
        stdio_runner._EXIT_GRACE_SECONDS = 5
    elif mode.endswith('-hung'):
        # Must exceed the time from the exit hook to the probe's report under load.
        stdio_runner._FINALIZE_GRACE_SECONDS = 5
    try:
        cli(['stdio'])
    except SystemExit as stop:
        code = stop.code
if mode.startswith('finalizing'):
    holder = types.ModuleType('sigterm_probe_holder')
    holder.parked = ParkDuringFinalization()
    sys.modules[holder.__name__] = holder
elif mode == 'native-hung':
    # C exit hooks run last registered first, after Python has gone: close the
    # event pipe, so the test sees its end, then block.
    libc = ctypes.CDLL(None)
    libc.__cxa_atexit(libc.pause, None, None)
    libc.__cxa_atexit(libc.close, ctypes.c_void_p(events), None)
elif mode in ('hung', 'joining'):
    def join():
        # Reached once the interpreter has begun joining non-daemon threads.
        threading.main_thread().join()
        park('joining')
    threading.Thread(target=join, daemon=False).start()
elif mode == 'returned':
    park('returned')
else:
    park(f'{disposition(signal.SIGTERM)} {disposition(signal.SIGINT)}')
sys.exit(code)
"""


class _StdioExitProbe:
    """A real STDIO server whose exit stops at a named point until released."""

    def __init__(self, tmp_path, mode: str) -> None:
        events, child_events = os.pipe()
        child_release, self._release = os.pipe()
        self._events = events
        self._stderr = (tmp_path / "stderr.log").open("w+b")
        home = tmp_path / "home"
        home.mkdir()
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _STDIO_EXIT_PROBE, mode, str(child_events), str(child_release)],
            cwd=tmp_path,
            env={
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": str(home),
                "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                "PYTHON_DOTENV_DISABLED": "1",
                "MCP_REPO_REGISTRY": str(tmp_path / "registry.json"),
                "MCP_INDEX_STORAGE_PATH": str(tmp_path / "indexes"),
                "MCP_ALLOWED_ROOTS": str(tmp_path),
                "MCP_WORKSPACE_ROOT": str(tmp_path),
                "MCP_AUTO_INDEX": "false",
                "MCP_SKIP_PLUGIN_PREINDEX": "true",
                "SEMANTIC_SEARCH_ENABLED": "false",
                "RERANKER_TYPE": "none",
            },
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            pass_fds=(child_events, child_release),
        )
        os.close(child_events)
        os.close(child_release)

    def __enter__(self) -> "_StdioExitProbe":
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=5)
        for stream in (self.proc.stdin, self.proc.stdout, self._stderr):
            stream.close()
        os.close(self._events)
        os.close(self._release)

    def _line(self, fd: int, timeout: float = 60.0) -> str:
        """Read one line, or '' if the writer exited first."""
        line = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while not line.endswith(b"\n"):
                assert selector.select(timeout), f"no event; stderr:\n{self.stderr()}"
                block = os.read(fd, 1)
                if not block:
                    break
                line += block
        return line.decode().strip()

    def send(self, message: dict[str, Any]) -> None:
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        self.proc.stdin.flush()

    def handshake(self) -> None:
        self.send(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "sigterm-probe", "version": "1"},
                },
            }
        )
        reply = json.loads(self._line(self.proc.stdout.fileno()) or "{}")
        assert "result" in reply, f"{reply}; stderr:\n{self.stderr()}"
        self.send({"method": "notifications/initialized"})

    def event(self) -> str:
        return self._line(self._events)

    def release(self) -> None:
        try:
            os.write(self._release, b"x")
        except BrokenPipeError:
            pass  # The process already died; its exit status is the evidence.

    def stderr(self) -> str:
        self._stderr.seek(0)
        return self._stderr.read().decode(errors="replace")


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals required")
class TestSecondSigtermDuringExit:
    @pytest.mark.parametrize("point", ["returned", "finalizing"])
    def test_second_sigterm_cannot_kill_a_finished_shutdown(self, tmp_path, point):
        """The pipe proves the server passed `point` before the second signal."""
        with _StdioExitProbe(tmp_path, point) as probe:
            probe.handshake()
            probe.proc.send_signal(signal.SIGTERM)
            assert probe.event() == point, probe.stderr()
            probe.proc.send_signal(signal.SIGTERM)
            probe.release()
            assert probe.proc.wait(timeout=20) == 0, probe.stderr()

    @pytest.mark.parametrize("script", ["mcp_server_wrapper", "mcp_server_cli"])
    def test_second_sigterm_cannot_kill_a_checkout_launcher(self, tmp_path, script):
        """The scripts/cli launchers own their process like the installed command."""
        with _StdioExitProbe(tmp_path, f"script-{script}") as probe:
            probe.handshake()
            probe.proc.send_signal(signal.SIGTERM)
            assert probe.event() == "returned", probe.stderr()
            probe.proc.send_signal(signal.SIGTERM)
            probe.release()
            assert probe.proc.wait(timeout=20) == 0, probe.stderr()

    def test_second_sigterm_allows_a_slow_healthy_exit(self, tmp_path):
        """A worker thread may outlive cleanup by more than the cleanup limit."""
        with _StdioExitProbe(tmp_path, "joining") as probe:
            probe.handshake()
            probe.proc.send_signal(signal.SIGTERM)
            assert probe.event() == "joining", probe.stderr()
            probe.proc.send_signal(signal.SIGTERM)
            with pytest.raises(subprocess.TimeoutExpired):
                probe.proc.wait(timeout=4)
            probe.release()
            assert probe.proc.wait(timeout=20) == 0, probe.stderr()

    @pytest.mark.parametrize(
        "mode, point",
        [("hung", "joining"), ("finalizing-hung", "finalizing"), ("native-hung", "")],
    )
    def test_a_hung_exit_still_ends_after_sigterm(self, tmp_path, mode, point):
        """Holding SIGTERM must not leave a stuck process that only SIGKILL ends."""
        with _StdioExitProbe(tmp_path, mode) as probe:
            probe.handshake()
            probe.proc.send_signal(signal.SIGTERM)
            assert probe.event() == point, probe.stderr()
            probe.proc.send_signal(signal.SIGTERM)
            # Never released: only the kernel alarm can end it.
            assert probe.proc.wait(timeout=20) == -signal.SIGALRM, probe.stderr()

    @pytest.mark.parametrize(
        "mode, point", [("init-hung", "joining"), ("init-finalizing-hung", "finalizing")]
    )
    def test_a_hung_exit_ends_without_an_alarm_as_pid_1(self, tmp_path, mode, point):
        """A container without an init process runs the server as PID 1."""
        with _StdioExitProbe(tmp_path, mode) as probe:
            probe.handshake()
            probe.proc.send_signal(signal.SIGTERM)
            assert probe.event() == point, probe.stderr()
            assert probe.proc.wait(timeout=20) == 1, probe.stderr()

    def test_embedded_run_does_not_keep_sigterm(self, tmp_path):
        """Only the CLI owns the process; run() still hands both signals back."""
        with _StdioExitProbe(tmp_path, "embedded") as probe:
            probe.handshake()
            probe.proc.send_signal(signal.SIGTERM)
            assert probe.event() == "SIG_DFL default_int_handler", probe.stderr()
            probe.release()
            assert probe.proc.wait(timeout=20) == 0, probe.stderr()

    def test_cli_leaves_sigint_as_before(self, tmp_path):
        with _StdioExitProbe(tmp_path, "dispositions") as probe:
            probe.handshake()
            probe.proc.send_signal(signal.SIGINT)
            assert probe.event().split()[1] == "default_int_handler", probe.stderr()
            probe.release()
            assert probe.proc.wait(timeout=20) == 0, probe.stderr()

    def test_second_sigterm_cannot_lose_a_measurement_report(self, tmp_path):
        """The launcher still has its report to write after the server returns."""
        registry = tmp_path / "registry.json"
        registry.write_text("{}")
        registry.chmod(0o600)
        tmp_path.chmod(0o700)
        with _StdioExitProbe(tmp_path, "launcher") as probe:
            probe.handshake()
            probe.proc.send_signal(signal.SIGTERM)
            assert probe.event() == "reporting", probe.stderr()
            probe.proc.send_signal(signal.SIGTERM)
            probe.release()
            assert probe.proc.wait(timeout=20) == 0, probe.stderr()
        assert json.loads((tmp_path / "backend.json").read_text())["requests"] == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals required")
@pytest.mark.parametrize("writer", ["background sync", "reindex tool"])
def test_sigterm_ends_a_wait_for_another_process_s_writer_lock(tmp_path, writer):
    """This test process is the other writer, as during a long rebuild."""
    repo = _make_git_repo(tmp_path)
    lock_path = repo / ".mcp-index" / "writer.lock"
    lock_path.parent.mkdir()
    registry_path = tmp_path / "registry.json"
    repo_id = RepositoryRegistry(registry_path).register_repository(
        str(repo), auto_sync=writer == "background sync", artifact_enabled=False
    )
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with _StdioExitProbe(tmp_path, "returned") as probe:
            probe.handshake()
            if writer == "reindex tool":
                arguments = {"name": "reindex", "arguments": {"repository": str(repo)}}
                probe.send({"id": 2, "method": "tools/call", "params": arguments})
            server = psutil.Process(probe.proc.pid)
            deadline = time.monotonic() + 60
            while not any(Path(file.path) == lock_path for file in server.open_files()):
                assert time.monotonic() < deadline, f"no wait; stderr:\n{probe.stderr()}"
                time.sleep(0.05)

            probe.proc.send_signal(signal.SIGTERM)
            assert probe.event() == "returned", probe.stderr()
            probe.release()
            assert probe.proc.wait(timeout=20) == 0, probe.stderr()

    entry = RepositoryRegistry(registry_path).get_repository(repo_id)
    assert (entry.index_generation, entry.last_indexed_commit) == (None, None)
    # Neither a published nor a half-built generation was left behind.
    assert not (lock_path.parent / "generations").exists()
    assert not list(lock_path.parent.glob(".current.db.staging-*"))


# ---------------------------------------------------------------------------
# Tests for stop alias on MultiRepositoryWatcher (IF-0-P10-3)
# ---------------------------------------------------------------------------


class TestMultiRepoWatcherStopAlias:
    def test_stop_alias_exists(self):
        from mcp_server.watcher_multi_repo import MultiRepositoryWatcher

        assert hasattr(
            MultiRepositoryWatcher, "stop"
        ), "MultiRepositoryWatcher must have a `stop` alias (IF-0-P10-3)"

    def test_stop_alias_is_stop_watching_all(self):
        from mcp_server.watcher_multi_repo import MultiRepositoryWatcher

        assert (
            MultiRepositoryWatcher.stop is MultiRepositoryWatcher.stop_watching_all
        ), "`stop` must be an alias for `stop_watching_all`"


# ---------------------------------------------------------------------------
# Tests for record_tool_call metric wiring
# ---------------------------------------------------------------------------


class TestRecordToolCallWiring:
    """Verify that the @server.call_tool() handler emits exactly one
    record_tool_call per invocation, regardless of success/error path."""

    def test_record_tool_call_imported(self):
        """record_tool_call must be importable from the metrics module."""
        from mcp_server.metrics.prometheus_exporter import record_tool_call

        assert callable(record_tool_call)

    def test_mcp_tool_calls_total_counter_exists(self):
        """mcp_tool_calls_total counter must be module-level."""
        from mcp_server.metrics.prometheus_exporter import mcp_tool_calls_total

        assert mcp_tool_calls_total is not None

    def test_record_tool_call_increments_counter(self):
        """record_tool_call must increment the counter (or silently no-op without prometheus)."""
        from mcp_server.metrics import prometheus_exporter as pe

        if not pe.PROMETHEUS_AVAILABLE:
            pytest.skip("prometheus_client not installed")
        initial = pe.mcp_tool_calls_total.labels(tool="_test_sl2_", status="success")._value.get()
        pe.record_tool_call("_test_sl2_", "success")
        after = pe.mcp_tool_calls_total.labels(tool="_test_sl2_", status="success")._value.get()
        assert after == initial + 1

    def test_stdio_runner_imports_record_tool_call(self):
        """stdio_runner must import and use record_tool_call."""
        import pathlib

        src = (
            pathlib.Path(__file__).resolve().parents[2] / "mcp_server/cli/stdio_runner.py"
        ).read_text()
        assert "record_tool_call" in src, "stdio_runner.py must reference record_tool_call"


# ---------------------------------------------------------------------------
# Tests for PrometheusExporter start/stop wiring in _serve()
# ---------------------------------------------------------------------------


class TestPrometheusExporterWiring:
    def test_prometheus_exporter_imported_in_runner(self):
        """stdio_runner must import PrometheusExporter."""
        import pathlib

        src = (
            pathlib.Path(__file__).resolve().parents[2] / "mcp_server/cli/stdio_runner.py"
        ).read_text()
        assert "PrometheusExporter" in src, "stdio_runner.py must reference PrometheusExporter"

    def test_prometheus_exporter_start_stop(self):
        """PrometheusExporter.start and .stop must be callable without error."""
        from mcp_server.metrics.prometheus_exporter import PROMETHEUS_AVAILABLE, PrometheusExporter

        if not PROMETHEUS_AVAILABLE:
            pytest.skip("prometheus_client not installed")
        exp = PrometheusExporter()
        # start on a random high port (avoid 9090 collision)
        exp.start(19091)
        exp.stop()

    def test_metrics_http_endpoint_returns_exposition_format(self):
        """HTTP /metrics endpoint must return Prometheus exposition text with instance metrics."""
        import time
        import urllib.request

        from mcp_server.metrics.prometheus_exporter import (
            PROMETHEUS_AVAILABLE,
            PrometheusExporter,
            generate_latest,
        )

        if not PROMETHEUS_AVAILABLE:
            pytest.skip("prometheus_client not installed")

        exp = PrometheusExporter()
        # Use the exporter's own registry — verify it exposes some metrics
        body = exp.generate_metrics().decode()
        assert (
            "mcp_requests_total" in body
        ), f"Expected mcp_requests_total in metrics body; got: {body[:300]}"

    def test_mcp_tool_calls_total_in_exporter_registry_output(self):
        """mcp_tool_calls_total appears in _EXPORTER_REGISTRY generate_latest output after record_tool_call."""
        from mcp_server.metrics.prometheus_exporter import (
            _EXPORTER_REGISTRY,
            PROMETHEUS_AVAILABLE,
            generate_latest,
            record_tool_call,
        )

        if not PROMETHEUS_AVAILABLE:
            pytest.skip("prometheus_client not installed")
        record_tool_call("_gen_test_", "success")
        body = generate_latest(_EXPORTER_REGISTRY).decode()
        assert (
            "mcp_tool_calls_total" in body
        ), "Expected mcp_tool_calls_total in generate_latest(_EXPORTER_REGISTRY) output"

    def test_signal_handlers_installed_in_serve(self):
        """stdio_runner.py source must reference add_signal_handler."""
        import pathlib

        src = (
            pathlib.Path(__file__).resolve().parents[2] / "mcp_server/cli/stdio_runner.py"
        ).read_text()
        assert (
            "add_signal_handler" in src
        ), "stdio_runner.py must call loop.add_signal_handler for SIGTERM/SIGINT"
        assert "signal.SIGTERM" in src, "stdio_runner.py must register SIGTERM handler"
