#!/usr/bin/env python3
# Shim: logic lives in mcp_server.cli.stdio_runner. The server writes its replies to
# the binary stdout stream, so a text wrapper here could never see them.
import sys
from pathlib import Path

# Run from a checkout without an installed package.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mcp_server.cli.stdio_runner import run  # noqa: E402

if __name__ == "__main__":
    # This owns the process: a SIGTERM that arrives while it exits must not kill it.
    run(owns_process=True)
