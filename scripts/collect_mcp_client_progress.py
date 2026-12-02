#!/usr/bin/env python3
"""Record the named client's admission outcome without using an account."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __package__:
    from . import protocol_receipts as receipts
else:
    import protocol_receipts as receipts


def client_version() -> str | None:
    executable = shutil.which("claude")
    if executable is None:
        return None
    with tempfile.TemporaryDirectory(prefix="mcp-client-version-") as directory:
        try:
            result = subprocess.run(
                [str(Path(executable).resolve()), "--version"],
                cwd=directory,
                env={"HOME": directory, "PATH": os.defpath, "CLAUDE_CONFIG_DIR": directory},
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=True,
                text=True,
            )
        except OSError, subprocess.SubprocessError:
            return None
    return parse_version(result.stdout)


def parse_version(output: str) -> str | None:
    match = re.fullmatch(r"([0-9]{1,4}(?:\.[0-9]{1,4}){2}) \(Claude Code\)\n?", output)
    return match[1] if match else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["measure"], required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        manifest = receipts.preflight(args.manifest, args.root, "MEASURE")
        receipts.read_measure_storage(args.root, manifest)
        version = client_version()
        value = {
            "schema": "mcp_protocol_client_progress.v1",
            "binding": receipts.binding(manifest),
            "storage_sha256": receipts.digest(args.root / "july-storage.json"),
            "collected_ns": time.time_ns(),
            "client": manifest["measure"]["client"],
            "version": version,
            "reference": manifest["measure"]["reference"],
            "operation": manifest["measure"]["operation"],
            "evidence_kind": "local_version_probe",
            "authority": manifest["measure"]["authority"],
            "observed_spend_usd": {"client": 0, "indexer": 0},
            "disposition": "open",
            "reason": (
                "native_invocation_not_authorized" if version else "client_version_unavailable"
            ),
            "owner": "MEASURE implementation lead",
            "next_condition": "authorized_fixture_july_call_with_native_observers",
        }
        receipts.publish(args.root / "client-progress.json", value)
    except receipts.ReceiptError, OSError, ValueError:
        print("MEASURE client collection rejected", file=sys.stderr)
        return 1
    print("MEASURE client disposition open")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
