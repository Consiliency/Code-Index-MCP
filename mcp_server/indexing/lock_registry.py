"""Per-repo reentrant lock registry (IF-0-P12-2)."""

import fcntl
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional

from ..config.index_folder import keep_out_of_git

#: How often a blocked writer retries, and so how soon it notices a shutdown.
_WAIT_POLL_SECONDS = 0.05


class WriterWaitCancelled(TimeoutError):
    """The wait for the writer lock was called off; the lock was never held.

    A ``TimeoutError``, so callers treat it like any other busy writer.
    """


class IndexingLockRegistry:
    """Thread-safe registry of per-repo RLocks.

    acquire(repo_id) returns the repo's RLock as a context manager.
    RLocks are reentrant: the same thread may acquire the same repo's lock
    multiple times without deadlocking.
    """

    def __init__(self) -> None:
        self._locks: Dict[str, threading.RLock] = {}
        self._registry_lock = threading.Lock()
        self._held = threading.local()
        self._waits_cancelled = threading.Event()

    def cancel_waits(self) -> None:
        """End every current and later wait for a contended lock (shutdown).

        Locks already held and locks that are free are not affected: cleanup
        may still need them.
        """
        self._waits_cancelled.set()

    def allow_waits(self) -> None:
        """Undo ``cancel_waits`` for a process that outlives its server.

        Call it only once the cancelled writers have ended: a waiter polls, so
        it can miss a cancellation that is undone at once.
        """
        self._waits_cancelled.clear()

    @contextmanager
    def waits_end_with(self, stopped: threading.Event):
        """End waits for a contended lock in this block once ``stopped`` is set.

        Only the calling thread is affected, however deep the wait is, so that
        stopping one worker leaves every other writer waiting.
        """
        outer = getattr(self._held, "stops", ())
        self._held.stops = (*outer, stopped)
        try:
            yield
        finally:
            self._held.stops = outer

    def _check_wait(self, repo_id: str, deadline: float) -> float:
        """Return how long a blocked writer may wait before it tries again."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Index writer busy for {repo_id}")
        stops = getattr(self._held, "stops", ())
        if self._waits_cancelled.is_set() or any(stopped.is_set() for stopped in stops):
            raise WriterWaitCancelled(f"Index writer wait called off for {repo_id}")
        return min(_WAIT_POLL_SECONDS, remaining)

    @contextmanager
    def acquire(self, repo_id: str, *, repo_path: Optional[Path] = None, timeout: float = 30.0):
        """Admit one writer across processes when a registered checkout is supplied.

        The lock lives outside generation files and is never removed on release.
        Calls without a checkout retain the legacy thread-only helper contract.
        """
        key = str(Path(repo_path).resolve()) if repo_path is not None else repo_id
        with self._registry_lock:
            if key not in self._locks:
                self._locks[key] = threading.RLock()
            lock = self._locks[key]
        deadline = time.monotonic() + timeout
        if not lock.acquire(timeout=0):
            while not lock.acquire(timeout=self._check_wait(repo_id, deadline)):
                pass
        try:
            if repo_path is None:
                yield
                return
            lock_path = Path(repo_path).resolve() / ".mcp-index" / "writer.lock"
            held = getattr(self._held, "paths", None)
            if held is None:
                held = self._held.paths = set()
            if lock_path in held:
                yield
                return
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            keep_out_of_git(lock_path.parent)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        self._waits_cancelled.wait(self._check_wait(repo_id, deadline))
                held.add(lock_path)
                try:
                    yield
                finally:
                    held.remove(lock_path)
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        finally:
            lock.release()


# Module-level singleton (IF-0-P12-2)
lock_registry: IndexingLockRegistry = IndexingLockRegistry()


# ---------------------------------------------------------------------------
# Live staged-build owner (Consiliency/Code-Index-MCP#145)
#
# A staged build holds the cross-process ``writer.lock`` for its whole run and
# leaves the published generation untouched until the publish swap. Readers may
# keep serving that published generation while the build runs, but only while
# its owner is provably alive: a crash mid-build must stay fail-closed. The
# owner record lives next to the writer lock; the lock itself is the liveness
# signal (the kernel drops a flock when its process dies), and the recorded
# pid, process start time and host rule out a different process holding it.
#
# Publishing removes the record. A build that ended without publishing leaves it
# behind if the next one has to know something: that the published index was
# left as it was admitted, for which commit semantic work may have ended a
# process, or that a failure is still on record. It is bound to registration
# and generation, so it says nothing about any other index.

_OWNER_FILE = "rebuild-owner.json"


class WriteGate(str, Enum):
    """What a persistent-write fence decided (Consiliency/Code-Index-MCP#145).

    ``FENCED``: a staged rebuild owns the target generation, or the
    registration or generation changed; work for it is obsolete. ``BUSY``:
    another writer (a sync, ``repository summarize``) holds the writer lock
    while the generation is unchanged; the write is retryable.
    """

    ALLOWED = "allowed"
    FENCED = "fenced"
    BUSY = "busy"

    def __bool__(self) -> bool:
        return self is WriteGate.ALLOWED

    @classmethod
    def of(cls, value: object) -> "WriteGate":
        """Normalize a fence's yield: True/False (legacy) or a WriteGate."""
        if isinstance(value, WriteGate):
            return value
        return cls.ALLOWED if value is True else cls.FENCED


def _index_lock_dir(repo_path: Path) -> Path:
    return Path(repo_path).resolve() / ".mcp-index"


def _proc_start_time(pid: int) -> Optional[str]:
    """Return the kernel start time of ``pid`` from Linux ``/proc``, else None."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # The command name may contain spaces or parentheses; fields follow the last ")".
    fields = stat.rsplit(")", 1)[-1].split()
    # Field 22 (starttime) is the 20th field after "pid (comm)".
    return f"proc:{fields[19]}" if len(fields) > 19 else None


def _psutil_start_time(pid: int) -> Optional[str]:
    """Return the process creation time from psutil (macOS and others), else None."""
    try:
        import psutil

        return f"psutil:{psutil.Process(pid).create_time()!r}"
    except Exception:  # noqa: BLE001 - no identity means not provably alive
        return None


def _process_start_time(pid: int) -> Optional[str]:
    """Return a stable start-time identity for ``pid``, or None when unavailable.

    None means the owner's identity cannot be proven, and callers treat that
    as a dead owner (fail closed).
    """
    return _proc_start_time(pid) or _psutil_start_time(pid)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def writer_lock_held(repo_path: Path) -> bool:
    """Return True when some process currently holds the repository writer lock.

    Probes with a non-blocking shared lock on a fresh descriptor, so a holder in
    this same process is detected too. Never creates the lock file.
    """
    try:
        fd = os.open(_index_lock_dir(repo_path) / "writer.lock", os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def index_identity(index_path: Any, generation: Optional[str]) -> Optional[int]:
    """The inode of the index file, or None unless the file is ``generation``.

    The inode tells a replaced file from the admitted one. The generation that
    the file itself names catches an older copy, whether it was put there before
    anyone looked or got the old file's inode number. Size and time do not help,
    since summaries are written into a published index, and a device number can
    change with a reboot. Only an index from before staged builds, which is not
    stored under its generation's name, may leave the generation out.
    """
    if not generation:
        return None
    try:
        path = Path(index_path).resolve()
        inode = path.stat().st_ino
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            row = connection.execute(
                "SELECT config_value FROM index_config WHERE config_key = 'index_generation'"
            ).fetchone()
    except OSError, TypeError, ValueError, sqlite3.Error:
        return None
    named = row[0] if row is not None else None
    return inode if named == generation or (named is None and path.stem != generation) else None


def _read_owner(repo_path: Path) -> Optional[dict]:
    try:
        owner = json.loads((_index_lock_dir(repo_path) / _OWNER_FILE).read_text())
    except OSError, ValueError:
        return None
    return owner if isinstance(owner, dict) else None


def _write_owner(repo_path: Path, owner: dict) -> bool:
    directory = _index_lock_dir(repo_path)
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{_OWNER_FILE}.", dir=directory)
        temporary = Path(name)
        with os.fdopen(fd, "w") as target:
            json.dump(owner, target)
        os.replace(temporary, directory / _OWNER_FILE)
        temporary = None
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def record_rebuild_owner(
    repo_path: Path,
    *,
    registration_id: Optional[str],
    published_generation: Optional[str],
    target_commit: str,
    semantic_commit: Optional[str] = None,
    index_file: Optional[int] = None,
    after_failure: bool = False,
) -> Optional[dict]:
    """Record this process as the owner of a staged build; None if unwritable.

    ``index_file`` is the :func:`index_identity` of a published index that was
    healthy when the build, or the restore of an archive, was admitted; neither
    ever modifies it. ``semantic_commit`` passes on the warning of an earlier
    build, see :func:`risky_semantic_commit`; :func:`begin_semantic_work` adds
    this build's own. ``after_failure`` says that the failure of an earlier
    build is still on record. See :func:`unpublished_build`.
    """
    intact = index_file is not None
    owner = {
        "token": os.urandom(16).hex(),
        "pid": os.getpid(),
        "process_start": _process_start_time(os.getpid()),
        "host": socket.gethostname(),
        "registration_id": registration_id,
        "published_generation": published_generation,
        "target_commit": target_commit,
        "started_at": datetime.now(timezone.utc).isoformat(),
        # Earlier versions keep the index in service only if this is true.
        "semantic": intact,
        "semantic_commit": semantic_commit,
        "published_intact": intact,
        "index_file": index_file,
        "after_failure": after_failure,
    }
    return owner if _write_owner(repo_path, owner) else None


def begin_semantic_work(repo_path: Path) -> None:
    """Record that this process's build starts semantic work, which could end the process."""
    owner = _read_owner(repo_path)
    if owner is not None:
        _set_semantic_commit(repo_path, owner, owner.get("target_commit"))


def end_semantic_work(repo_path: Path, earlier: Optional[str]) -> None:
    """Record that it is over for now; only the ``earlier`` warning is left."""
    _set_semantic_commit(repo_path, _read_owner(repo_path), earlier)


def _set_semantic_commit(repo_path: Path, owner: Optional[dict], commit: Optional[str]) -> None:
    if (
        owner is not None
        and owner.get("pid") == os.getpid()
        and owner.get("host") == socket.gethostname()
        and owner.get("ended") is not True
        and owner.get("semantic_commit") != commit
    ):
        _write_owner(repo_path, {**owner, "semantic_commit": commit})


def clear_rebuild_owner(repo_path: Path, token: str) -> None:
    """Remove the owner record if it is still ours. Never raises."""
    try:
        if (_read_owner(repo_path) or {}).get("token") == token:
            (_index_lock_dir(repo_path) / _OWNER_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def end_rebuild_owner(
    repo_path: Path,
    token: str,
    *,
    index_kept: bool,
    semantic_commit: Optional[str],
    after_failure: bool = False,
) -> bool:
    """End our record without a publish; return whether it vouches for the index.

    Call it before the registry names the outcome. ``semantic_commit`` passes on
    the warning of an earlier build: this one ended in an orderly way, so its
    own semantic work did no harm.
    """
    owner = _read_owner(repo_path)
    if owner is None or owner.get("token") != token:
        return False
    # Someone may have found the index replaced meanwhile.
    index_kept = index_kept and owner.get("published_intact") is True
    if index_kept or semantic_commit:
        owner.update(
            ended=True,
            semantic=False,
            semantic_commit=semantic_commit,
            published_intact=index_kept,
            after_failure=after_failure,
        )
        if _write_owner(repo_path, owner):
            return index_kept
    clear_rebuild_owner(repo_path, token)
    return False


def distrust_index(
    repo_path: Path, *, registration_id: Optional[str], published_generation: Optional[str]
) -> None:
    """Take back what a record says about an index file that was replaced."""
    owner = _read_owner(repo_path)
    if (
        owner is not None
        and owner.get("registration_id") == registration_id
        and owner.get("published_generation") == published_generation
        and (owner.get("published_intact") is True or owner.get("semantic") is True)
    ):
        owner.update(
            semantic=False, semantic_commit=risky_semantic_commit(owner), published_intact=False
        )
        _write_owner(repo_path, owner)


def unpublished_build(
    repo_path: Path,
    *,
    registration_id: Optional[str],
    published_generation: Optional[str],
) -> Optional[dict]:
    """The record of the last build of this generation that did not publish, else None.

    It said so itself, or its process is provably gone: a killed process can
    neither publish nor report, and an embedding call that outlives the semantic
    deadline ends its process. Any doubt returns None.
    """
    owner = _read_owner(repo_path)
    if (
        owner is None
        or owner.get("registration_id") != registration_id
        or owner.get("published_generation") != published_generation
    ):
        return None
    if owner.get("ended") is True:
        return owner
    pid = owner.get("pid")
    if not isinstance(pid, int) or pid <= 0 or owner.get("host") != socket.gethostname():
        return None
    if not _pid_alive(pid):
        return owner
    recorded_start = owner.get("process_start")
    current_start = _process_start_time(pid)
    reused = recorded_start and current_start and current_start != recorded_start
    return owner if reused else None


def risky_semantic_commit(owner: Optional[dict]) -> Optional[str]:
    """The commit whose semantic work may have ended the process of an unpublished build."""
    if owner is None:
        return None
    if "semantic_commit" in owner:
        commit = owner["semantic_commit"]
    else:  # Earlier versions warned from the first second of a build.
        commit = owner.get("target_commit") if owner.get("semantic") is True else None
    return commit if isinstance(commit, str) else None


def names_index_file(owner: dict, info: Any) -> bool:
    """Whether ``info``'s index file is the healthy one that the build began with."""
    current = index_identity(
        getattr(info, "index_path", None), getattr(info, "index_generation", None)
    )
    # Earlier versions recorded no file. The generation inside it must do then.
    return current is not None and owner.get("index_file", current) == current


def kept_index(info: Any) -> Optional[dict]:
    """The record of an unpublished build that left ``info``'s index as it was, else None.

    It vouches only for the file that was admitted as healthy.
    """
    owner = unpublished_build(
        Path(info.path),
        registration_id=getattr(info, "registration_id", None),
        published_generation=getattr(info, "index_generation", None),
    )
    if owner is None or owner.get("published_intact", owner.get("semantic")) is not True:
        return None
    return owner if names_index_file(owner, info) else None


def failed_build_kept_index(info: Any) -> bool:
    """Whether ``info`` carries a failed build that never touched its published index.

    The next build replaces the record of the failed one shortly before it marks
    the registry entry. Until then its own record vouches for the same index.
    """
    if getattr(info, "staleness_reason", None) != "partial_index_failure":
        return False
    if kept_index(info) is not None:
        return True
    owner = serving_rebuild_owner(info) or {}
    return owner.get("after_failure") is True and owner.get("published_intact") is True


def serving_rebuild_owner(info: Any) -> Optional[dict]:
    """The live owner of a build that began with the index file that is there now.

    An index that was not healthy when the build began does not get back into
    service because of it.
    """
    owner = live_rebuild_owner(
        Path(info.path),
        registration_id=getattr(info, "registration_id", None),
        published_generation=getattr(info, "index_generation", None),
    )
    return owner if owner is not None and names_index_file(owner, info) else None


def live_rebuild_owner(
    repo_path: Path,
    *,
    registration_id: Optional[str],
    published_generation: Optional[str],
) -> Optional[dict]:
    """Return the owner record of a staged build whose owner is alive, else None.

    Alive means: the record names this registration and the generation that is
    still published, it was written on this host, its pid exists with the same
    start time, and the writer lock is held. Any doubt returns None, which
    keeps the caller fail-closed; that includes a start time that was not
    recorded or cannot be read now, since a reused pid would otherwise pass.
    """
    owner = _read_owner(repo_path)
    if owner is None or owner.get("ended") is True:
        return None
    pid = owner.get("pid")
    if (
        not isinstance(pid, int)
        or pid <= 0
        or owner.get("registration_id") != registration_id
        or owner.get("published_generation") != published_generation
        or owner.get("host") != socket.gethostname()
        or not _pid_alive(pid)
    ):
        return None
    recorded_start = owner.get("process_start")
    if (
        not isinstance(recorded_start, str)
        or not recorded_start
        or _process_start_time(pid) != recorded_start
    ):
        return None
    if not writer_lock_held(repo_path):
        return None
    return owner
