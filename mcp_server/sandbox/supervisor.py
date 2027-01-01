"""Sandbox supervisor with bounded IPC and explicit worker ownership."""

from __future__ import annotations

import logging
import os
import selectors
import signal
import subprocess
import threading
import time
import uuid
from typing import Any, List, Optional, cast

from mcp_server.core.errors import MCPError
from mcp_server.sandbox.capabilities import CapabilitySet
from mcp_server.sandbox.protocol import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_LINE_BYTES,
    Envelope,
    ProtocolError,
    decode,
    encode,
)

logger = logging.getLogger(__name__)

#: The system counts ``CapabilitySet.cpu_seconds`` over a worker's whole life. A worker
#: that has used this share of it is replaced before its next request, so that the
#: number of requests does not matter and each keeps at least the rest (#222).
_REPLACE_AT_CPU_SHARE = 1 / 3


class SandboxCallError(MCPError):
    """Raised on the host when the worker returns an error envelope."""

    def __init__(self, payload: dict):
        self.error_type = payload.get("type", "Unknown")
        self.error_message = payload.get("message", "")
        super().__init__(f"{self.error_type}: {self.error_message}", details=payload)


class SandboxTimeout(MCPError):
    """Raised only after a timed-out worker has been terminated and reaped."""


class SandboxSupervisor:
    def __init__(self, worker_cmd: List[str], capabilities: CapabilitySet) -> None:
        self._worker_cmd = list(worker_cmd)
        self._capabilities = capabilities
        self._proc: Optional[subprocess.Popen] = None
        self._call_lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._closed = False
        self._binding: Optional[dict] = None
        self._bound_proc: Optional[subprocess.Popen] = None
        self._start_cpu = 0.0

    def _ensure_spawned(self) -> subprocess.Popen:
        with self._lifecycle_lock:
            if self._closed:
                raise SandboxCallError(
                    {"type": "SupervisorClosed", "message": "sandbox supervisor is closed"}
                )
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            if self._proc is not None:
                self._reap(self._proc)
            self._proc = subprocess.Popen(
                self._worker_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                # Protocol error envelopes retain typed diagnostics. Arbitrary child
                # stderr is neither a trusted diagnostic nor a safe unbounded pipe.
                stderr=subprocess.DEVNULL,
                bufsize=0,
                start_new_session=os.name == "posix",
            )
            for stream in (self._proc.stdin, self._proc.stdout):
                assert stream is not None
                os.set_blocking(stream.fileno(), False)
            return self._proc

    @property
    def worker_pid(self) -> Optional[int]:
        """Return the live worker PID without spawning a worker."""
        proc = self._proc
        return None if proc is None or proc.poll() is not None else proc.pid

    @property
    def is_worker_running(self) -> bool:
        return self.worker_pid is not None

    def worker_rss_bytes(self) -> int:
        pid = self.worker_pid
        if pid is None:
            return 0
        try:
            import psutil

            return int(psutil.Process(pid).memory_info().rss)
        except Exception as exc:
            raise RuntimeError(f"cannot measure sandbox worker ({type(exc).__name__})") from None

    @staticmethod
    def _cpu_seconds_used(proc: subprocess.Popen) -> float:
        """CPU time of the worker itself; 0 if it cannot be read."""
        try:
            import psutil

            times = psutil.Process(proc.pid).cpu_times()
            return float(times.user + times.system)
        except Exception:
            return 0.0

    def _discard_used_worker(self) -> None:
        """Between two requests, end a worker that nears its CPU limit."""
        proc = self._proc
        # Workers have a CPU limit on POSIX systems only.
        if os.name != "posix" or proc is None or proc.poll() is not None:
            return
        # Where a start is slow, it must not use up every new worker's share.
        share = max(self._capabilities.cpu_seconds * _REPLACE_AT_CPU_SHARE, 2 * self._start_cpu)
        if self._cpu_seconds_used(proc) >= share:
            logger.debug("Replacing sandbox worker %d before its CPU limit", proc.pid)
            try:
                self._discard(proc)
            except subprocess.TimeoutExpired:
                # Killed, but slow to go. The next request gets a new worker anyway.
                logger.warning("Sandbox worker %d is slow to end", proc.pid)

    @staticmethod
    def _reap(proc: subprocess.Popen) -> None:
        # Each POSIX worker owns a new process group, including its subprocesses.
        try:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            elif proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif proc.poll() is None:
                proc.kill()
            proc.wait(timeout=1.0)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def _discard(self, proc: subprocess.Popen) -> None:
        with self._lifecycle_lock:
            if self._proc is proc:
                self._proc = None
                self._reap(proc)

    def _wait(self, stream: Any, event: int, deadline: float) -> None:
        with selectors.DefaultSelector() as selector:
            selector.register(stream, event)
            while True:
                if self._closed or stream.closed:
                    raise OSError("sandbox transport closed")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxTimeout("Sandbox request deadline exceeded")
                if selector.select(min(remaining, 0.05)):
                    return

    def _exchange(self, proc: subprocess.Popen, request: bytes, deadline: float) -> bytes:
        assert proc.stdin is not None and proc.stdout is not None
        offset = 0
        while offset < len(request):
            self._wait(proc.stdin, selectors.EVENT_WRITE, deadline)
            try:
                offset += os.write(proc.stdin.fileno(), request[offset : offset + 65536])
            except BlockingIOError:
                continue
        response = bytearray()
        while True:
            self._wait(proc.stdout, selectors.EVENT_READ, deadline)
            try:
                part = os.read(proc.stdout.fileno(), 65536)
            except BlockingIOError:
                continue
            if not part:
                message = "worker output closed"
                limit = self._capabilities.cpu_seconds
                # /proc counts in ticks of 10 ms.
                if os.name == "posix" and self._cpu_seconds_used(proc) >= limit - 0.05:
                    message = f"worker reached its limit of {limit} CPU seconds"
                raise SandboxCallError({"type": "WorkerExited", "message": message})
            response.extend(part)
            if len(response) > MAX_LINE_BYTES:
                raise SandboxCallError({"type": "ProtocolError", "message": "response too large"})
            if b"\n" in response:
                return bytes(response)

    def call(
        self,
        method: str,
        payload: dict,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> dict:
        with self._call_lock:
            self._discard_used_worker()
            if method == "bind":
                # Before the start and the request: if one fails, no later request may
                # run with the payload before this one.
                self._binding = payload
            proc = self._ensure_spawned()
            deadline = time.monotonic() + timeout
            if method == "bind":
                return self._bind(proc, payload, deadline)
            if self._binding is not None and proc is not self._bound_proc:
                self._bind(proc, self._binding, deadline)
            return self._request(proc, method, payload, deadline)

    def _bind(self, proc: subprocess.Popen, payload: dict, deadline: float) -> dict:
        """Bind ``proc`` and note what its start cost."""
        result = self._request(proc, "bind", payload, deadline)
        # The plugin registry binds before every file: only the first one is the start.
        if proc is not self._bound_proc:
            self._bound_proc = proc
            self._start_cpu = self._cpu_seconds_used(proc)
        return result

    def _request(self, proc: subprocess.Popen, method: str, payload: dict, deadline: float) -> dict:
        call_id = uuid.uuid4().hex
        env = Envelope(v=1, id=call_id, kind="call", method=method, payload=payload)
        try:
            line = self._exchange(proc, encode(env), deadline)
            resp = decode(line)
            if resp.kind == "error" and resp.method == "startup" and not resp.id:
                raise SandboxCallError(resp.payload)
            if resp.id != call_id:
                raise SandboxCallError(
                    {"type": "ResponseMismatch", "message": "response request ID mismatch"}
                )
            if resp.kind == "error":
                raise SandboxCallError(resp.payload)
            if resp.kind != "result":
                raise SandboxCallError(
                    {"type": "UnexpectedKind", "message": "expected a result envelope"}
                )
            return cast(dict[str, Any], resp.payload)
        except BaseException as exc:
            self._discard(proc)
            if isinstance(exc, (OSError, ValueError, ProtocolError)):
                raise SandboxCallError(
                    {"type": type(exc).__name__, "message": "sandbox transport failed"}
                ) from None
            raise

    def close(self) -> None:
        # Do not wait for the request lock: close must interrupt blocked IPC.
        with self._lifecycle_lock:
            self._closed = True
            if self._proc is not None:
                proc, self._proc = self._proc, None
                self._reap(proc)
