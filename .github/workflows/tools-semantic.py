"""Run the existing orthogonal canary against the retained TOOLS wheel."""
import contextlib
import os
from pathlib import Path
import secrets
import shlex
import socket
import subprocess
import sys
import threading
import time
from argparse import Namespace

sys.path.insert(0, os.getcwd())
from scripts.protocol_receipts import load, publish
from scripts import semantic_canary
from tests.integration.test_semantic_canary_container import DIMENSION, MODEL, loopback_provider


def unused_port():
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        return bound.getsockname()[1]


private = Path(os.environ["MCP_TOOLS_QUALIFICATION_ROOT"])
install = load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
entrypoint = Path(install["entrypoint"])
assert entrypoint.is_file()
adapter = private / "capped-index-it-mcp"
adapter.write_text(
    '#!/bin/sh\nexport MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512\n'
    'export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2\n'
    'exec ' + shlex.quote(str(entrypoint)) + ' "$@"\n'
)
adapter.chmod(0o700)
http_port, grpc_port = unused_port(), unused_port()
assert http_port != grpc_port
key = secrets.token_urlsafe(36)
token = secrets.token_urlsafe(36)
provider = loopback_provider(token)
thread = threading.Thread(target=provider.serve_forever, daemon=True)
thread.start()
qdrant_url = f"http://127.0.0.1:{http_port}"
qdrant_env = {
    "PATH": os.defpath,
    "QDRANT__SERVICE__HOST": "127.0.0.1",
    "QDRANT__SERVICE__HTTP_PORT": str(http_port),
    "QDRANT__SERVICE__GRPC_PORT": str(grpc_port),
    "QDRANT__SERVICE__API_KEY": key,
    "QDRANT__SERVICE__MAX_WORKERS": "2",
    "QDRANT__STORAGE__STORAGE_PATH": str(private / "qdrant-storage"),
    "QDRANT__STORAGE__PERFORMANCE__MAX_SEARCH_THREADS": "2",
    "QDRANT__STORAGE__PERFORMANCE__MAX_OPTIMIZATION_THREADS": "1",
    "QDRANT__TELEMETRY_DISABLED": "true",
    "RAYON_NUM_THREADS": "2",
    "TOKIO_WORKER_THREADS": "2",
}
os.environ["QDRANT_API_KEY"] = key
os.environ[semantic_canary.DEFAULT_EMBEDDER_KEY_ENV] = token
try:
    with subprocess.Popen(
        [os.environ["MCP_TOOLS_QDRANT_BIN"]], cwd=private, env=qdrant_env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as qdrant:
        try:
            for _ in range(150):
                assert qdrant.poll() is None, "qdrant_exited"
                with contextlib.suppress(OSError):
                    if semantic_canary.anonymous_status(qdrant_url) == 401:
                        break
                time.sleep(0.1)
            else:
                raise AssertionError("qdrant_not_ready")
            result = semantic_canary.run_canary(Namespace(
                qdrant_url=qdrant_url,
                embedder_url=f"http://127.0.0.1:{provider.server_port}/v1",
                enrichment_url=None,
                enrichment_model="chat",
                model=MODEL,
                dimension=DIMENSION,
                embedder_key_env=semantic_canary.DEFAULT_EMBEDDER_KEY_ENV,
                entrypoint=str(adapter),
                timeout=300.0,
                tool_timeout=180.0,
            ))
            assert result["result"] == "pass" and result["failed_check"] is None
            publish(private / "semantic-canary.json", {
                "schema": "mcp_protocol_tools_semantic_canary.v1",
                "runtime_revision": install["source_revision"],
                "wheel_sha256": install["wheel_sha256"],
                "provider": "deterministic_loopback",
                "qdrant_version": "1.17.0",
                "mode": "installed_stdio",
                "observations": ["staged_reindex", "semantic_ready", "two_orthogonal_queries", "authenticated_qdrant"],
                "timings_seconds": result["timings_seconds"],
            })
        finally:
            qdrant.terminate()
            try:
                qdrant.wait(10)
            except subprocess.TimeoutExpired:
                qdrant.kill()
                qdrant.wait(10)
finally:
    provider.shutdown()
    provider.server_close()
    thread.join(5)
