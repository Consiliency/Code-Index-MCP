#!/usr/bin/env python3
"""Exercise termination against the installed MCP entrypoint and synthetic registry."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import selectors
import signal
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import psutil


def send(proc, method, params=None, request_id=None):
    message = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    if request_id is not None:
        message["id"] = request_id
    proc.stdin.write(json.dumps(message).encode() + b"\n")
    proc.stdin.flush()


def receive(proc, request_id, timeout=60):
    deadline = time.monotonic() + timeout
    buffer = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while time.monotonic() < deadline:
            if not selector.select(min(0.1, deadline - time.monotonic())):
                continue
            block = os.read(proc.stdout.fileno(), 65536)
            if not block:
                raise AssertionError("server exited before response")
            buffer.extend(block)
            while b"\n" in buffer:
                line, _, rest = buffer.partition(b"\n")
                buffer = bytearray(rest)
                payload = json.loads(line)
                if payload.get("id") == request_id:
                    assert "error" not in payload, payload
                    return payload["result"]
    raise AssertionError("server response deadline exceeded")


MODES = ("sigterm", "sigint", "eof", "repeated", "partial_input", "inflight")


def run(root: Path, entrypoint: str, env: dict[str, str], modes: tuple[str, ...] = MODES):
    import mcp_server

    assert "site-packages" in Path(mcp_server.__file__).parts, "checkout imports are not acceptance"
    receipts = []
    fixture = root / "fixture"
    worker_source = fixture / "worker_synthetic.js"
    worker_source.write_text("export function PRIVATE_QUERY_SENTINEL_73051() { return 73051; }\n")

    def commit_fixture(path=worker_source):
        subprocess.run(["git", "add", path.name], cwd=fixture, env=env, check=True, timeout=10)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Smoke",
                "-c",
                "user.email=smoke@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "Synthetic lifecycle input",
            ],
            cwd=fixture,
            env=env,
            check=True,
            timeout=10,
        )

    commit_fixture()
    hold = root / "rebuild.hold"
    for mode in modes:
        log = root / f"safety-{mode}.log"
        mode_env = dict(env)
        if mode == "inflight":
            # Park the staged rebuild at a pre-publication checkpoint while the
            # hold file exists, so a writer is deterministically in flight when
            # SIGTERM arrives (no reliance on a slow fixture; #116 review S1).
            mode_env["MCP_TEST_REBUILD_HOLD_STAGE"] = "stage_created"
            mode_env["MCP_TEST_REBUILD_HOLD_FILE"] = str(hold)
        with log.open("wb") as stderr:
            proc = subprocess.Popen(
                [entrypoint, "stdio"],
                cwd=root,
                env=mode_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
            )
            children = []
            try:
                send(
                    proc,
                    "initialize",
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "safety-probe", "version": "1"},
                    },
                    1,
                )
                receive(proc, 1)
                send(proc, "notifications/initialized")
                send(
                    proc,
                    "tools/call",
                    {"name": "reindex", "arguments": {"repository": str(fixture)}},
                    2,
                )
                indexed = receive(proc, 2)
                assert not indexed.get("isError"), indexed
                # A committed JavaScript rebuild exercises an actual plugin worker.
                worker_source.write_text(
                    f"export function PRIVATE_QUERY_SENTINEL_73051() {{ return {len(receipts)}; }}\n"
                )
                commit_fixture()
                send(
                    proc,
                    "tools/call",
                    {
                        "name": "reindex",
                        "arguments": {"repository": str(fixture)},
                    },
                    20,
                )
                indexed = receive(proc, 20)
                assert not indexed.get("isError"), indexed
                # Fault-inject only the synthetic file hash to exercise worker-backed
                # scoped recovery after a committed full rebuild has returned ready.
                from mcp_server.storage.repository_registry import RepositoryRegistry

                registered = RepositoryRegistry(root / "registry.json").list_all()[0]
                with sqlite3.connect(registered.index_path) as connection:
                    changed = connection.execute(
                        "UPDATE files SET content_hash='synthetic-stale-hash' WHERE relative_path=?",
                        (worker_source.name,),
                    ).rowcount
                    assert changed == 1
                observed = {}
                stop_observing = threading.Event()

                def observe_workers():
                    while not stop_observing.wait(0.01):
                        try:
                            for child in psutil.Process(proc.pid).children(recursive=True):
                                observed[child.pid] = child
                        except psutil.NoSuchProcess:
                            return

                observer = threading.Thread(target=observe_workers, daemon=True)
                observer.start()
                try:
                    send(
                        proc,
                        "tools/call",
                        {
                            "name": "reindex",
                            "arguments": {"repository": str(fixture), "path": str(worker_source)},
                        },
                        21,
                    )
                    indexed = receive(proc, 21)
                    assert not indexed.get("isError"), indexed
                finally:
                    stop_observing.set()
                    observer.join(timeout=2)
                send(proc, "tools/call", "PRIVATE_QUERY_SENTINEL_73051", 999)
                send(
                    proc,
                    "tools/call",
                    {
                        "name": "search_code",
                        "arguments": {
                            "query": "PRIVATE_QUERY_SENTINEL_73051",
                            "repository": str(fixture),
                        },
                    },
                    3,
                )
                response = receive(proc, 3)
                assert not response.get("isError")
                found = json.loads(
                    "".join(block["text"] for block in response["content"] if "text" in block)
                )
                assert found if isinstance(found, list) else found.get("results"), found
                children = list(observed.values())
                assert children, "no installed plugin child was exercised"
                connections = psutil.Process(proc.pid).net_connections(kind="tcp")
                ports = [
                    connection.laddr.port
                    for connection in connections
                    if connection.status == "LISTEN"
                ]
                assert all(
                    connection.laddr.ip == "127.0.0.1"
                    for connection in connections
                    if connection.status == "LISTEN"
                )
                admitted = False
                generation_before = None
                if mode == "inflight":
                    from mcp_server.storage.repository_registry import RepositoryRegistry

                    registry_path = root / "registry.json"
                    generation_before = (
                        RepositoryRegistry(registry_path).list_all()[0].index_generation
                    )
                    held = Path(f"{hold}.held")
                    held.unlink(missing_ok=True)
                    hold.write_text("hold\n")
                    send(
                        proc,
                        "tools/call",
                        {
                            "name": "reindex",
                            "arguments": {"repository": str(fixture)},
                        },
                        4,
                    )
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline and not held.exists():
                        time.sleep(0.01)
                    assert held.exists(), "inflight writer never reached its checkpoint"
                    admitted = "index_publication_pending" in registry_path.read_text()
                    assert admitted, "inflight writer was not observed admitted"
                start = time.monotonic()
                if mode == "eof":
                    proc.stdin.close()
                else:
                    if mode == "partial_input":
                        proc.stdin.write(b'{"jsonrpc":')
                        proc.stdin.flush()
                    proc.send_signal(signal.SIGINT if mode == "sigint" else signal.SIGTERM)
                    if mode == "repeated":
                        # Keep signalling until the process is gone, so every stage of
                        # the exit sees a SIGTERM instead of one timed guess (#161).
                        while proc.poll() is None and time.monotonic() - start < 6:
                            time.sleep(0.01)
                            proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=6)
                duration = time.monotonic() - start
                assert duration <= 5, (mode, duration)
                # Including inflight: shutdown asks the writer to stop before it
                # publishes, so cleanup finishes inside the grace window and the
                # watchdog never force-exits (rc 1) a healthy service.
                assert proc.returncode == 0, (mode, proc.returncode)
                live = [
                    child.pid
                    for child in children
                    if child.is_running() and child.status() != psutil.STATUS_ZOMBIE
                ]
                assert not live, live
                for port in ports:
                    with socket.socket() as listener:
                        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        listener.bind(("127.0.0.1", port))
                if mode == "inflight":
                    from mcp_server.storage.repository_registry import RepositoryRegistry

                    after = RepositoryRegistry(root / "registry.json").list_all()[0]
                    # The parked generation was abandoned, never published, and
                    # recorded as a recoverable failure (not left pending).
                    assert after.index_generation == generation_before, after.index_generation
                    assert after.staleness_reason == "partial_index_failure", after.staleness_reason
                    assert hold.exists(), "shutdown, not the hold file, released the writer"
                    raw = json.loads((root / "registry.json").read_text())
                    assert "RebuildShutdownRequested" in json.dumps(raw), raw
                assert "PRIVATE_QUERY_SENTINEL_73051" not in log.read_text()
                receipts.append(
                    {
                        "mode": mode,
                        "exit_code": proc.returncode,
                        "exit_seconds": round(duration, 3),
                        "owned_children_observed": len(children),
                        "surviving_children": live,
                        "metrics_ports": ports,
                        "inflight_admitted": admitted,
                    }
                )
            finally:
                if proc.poll() is None:
                    descendants = psutil.Process(proc.pid).children(recursive=True)
                    for child in descendants:
                        try:
                            child.kill()
                        except psutil.NoSuchProcess:
                            pass
                    proc.kill()
                    proc.wait(timeout=5)
                for stream in (proc.stdin, proc.stdout):
                    if stream is not None and not stream.closed:
                        stream.close()
        if mode == "inflight":
            hold.unlink(missing_ok=True)
            Path(f"{hold}.held").unlink(missing_ok=True)
    print(json.dumps({"installed_lifecycle": "passed", "uid": os.getuid(), "cases": receipts}))
    worker_source.unlink()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--entrypoint", default="index-it-mcp")
    parser.add_argument("--mode", choices=MODES, help="Run one mode instead of all of them")
    parser.add_argument("--repeat", type=int, default=1, help="Times to run the selected modes")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    spec = importlib.util.spec_from_file_location(
        "runtime_probe", Path(__file__).with_name("installed_runtime_smoke.py")
    )
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    try:
        modes = ((args.mode,) if args.mode else MODES) * args.repeat
        run(args.root, args.entrypoint, probe.environment(args.root), modes)
    finally:
        # Last use of the synthetic root in both wheel and container smoke: drop a
        # private grammar cache under it and leave the rest removable by the host
        # fixture owner, the same way installed_runtime_smoke sweeps (#116 N3).
        probe.release_synthetic_root(args.root, final=True)


if __name__ == "__main__":
    main()
