#!/usr/bin/env python3
"""Compare the delimited MEASURE operator note with the original receipts."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

if __package__:
    from . import protocol_receipts as receipts
else:
    import protocol_receipts as receipts

START = "<!-- V14 MEASURE START -->"
END = "<!-- V14 MEASURE END -->"


def render(root: Path, manifest: dict) -> str:
    storage = receipts.read_measure_storage(root, manifest)
    client = receipts.read_client_original(root, manifest)
    rows = []
    for node, (scope, timing, arm) in receipts.MEASURE_CASES.items():
        if arm != "cancel":
            continue
        value = storage["cases"][node]
        if scope == "summary":
            effect = (
                f'{value["fixture_rows"]} preexisting fixture row, '
                f'{value["earlier_rows"]} rows committed by the earlier request batch, '
                f'{value["target_at_barrier"]} of {value["target_rows"]} target rows at the barrier, '
                f'{value["target_at_drain"]} after drain'
            )
        else:
            barrier = value["barrier"]
            drain = value["drain"]
            selection = "new generation" if barrier["promoted"] else "previous generation"
            effect = (
                f'{barrier["stage"]["count"]} committed stage markers and '
                f'{barrier["selected"]["count"]} selected markers in the {selection} at cancel. '
                f'Drain selected the published generation with {drain["selected"]["count"]} markers'
            )
        rows.append(f"| {scope} | {timing.replace('_', ' ')} | {effect} |")
    if client["schema"] == "mcp_protocol_client_progress.v1":
        reason = {
            "native_invocation_not_authorized": "Native invocation authority is absent.",
            "client_version_unavailable": "The offline verifier did not establish an installed client version.",
            "client_version_probe_skipped": "The offline collection skipped the client version probe. Native invocation authority is absent.",
        }[client["reason"]]
        client_details = [
            f"{reason} Native July negotiation, token, timeout, status and full-operation duration "
            "remain unobserved. Observed client and indexer spend was $0.",
            f'Owner: {client["owner"]}. Next condition: complete a fixture-only July status call '
            "with independent native status and deadline observations before full reindex.",
        ]
    else:
        client_details = [
            "The native launcher uses the allowlisted fixture projection for client-facing frames.",
            f'Recorded reason: {client["reason"].replace("_", " ")}.',
        ]
        if client["next_condition"] is not None:
            client_details.append(
                f'Owner: {client["owner"]}. Next condition: '
                f'{client["next_condition"].replace("_", " ")}.'
            )
    return "\n".join(
        [
            START,
            "## V14 MEASURE cancellation and client evidence",
            "",
            f'- July storage receipt SHA-256 `{receipts.digest(root / "july-storage.json")}`',
            f'- Named-client receipt SHA-256 `{receipts.digest(root / "client-progress.json")}`',
            "",
            "| Operation | Cancel barrier | Observed storage effect |",
            "| --- | --- | --- |",
            *rows,
            "",
            "The retained entrypoint negotiated July, handled an ordinary status call and returned a "
            "provider-unavailable result for summaries. The cancellation rows come from instrumented "
            "production writer paths in disposable stores with matched uncancelled runs. The scoped "
            "fixture used a ready registration with older selected file rows. The summary fixture "
            "supplied a deterministic provider. One process probed the held writer lock and a "
            "separate process acquired it after release. Counts describe the three changed markers. "
            "Fresh reads confirmed the baseline markers while the previous generation was selected.",
            "",
            "The cancelled requests produced zero related notifications or responses through "
            "transport EOF. Each unrelated request received exactly one response, including the "
            "successful calls after writer settlement. Synchronous token suppression remains "
            "unexercised because "
            "these writers emitted no progress notifications.",
            "",
            f'Client pair: {client["client"]} {client["version"] or "(version unavailable)"} and the '
            f'whole-repository reindex of {client["reference"]}. Disposition: **{client["disposition"]}**.',
            *client_details,
            END,
        ]
    )


def validate(note: str, expected: str) -> None:
    receipts.require(note.count(START) == note.count(END) == 1, "measure_note_delimiters")
    start, end = note.index(START), note.index(END) + len(END)
    receipts.require(note[start:end] == expected, "measure_note_projection")


def validate_snapshot(path: Path, root: Path, manifest: dict) -> None:
    """The successor note is an isolated snapshot, with no unverified prose."""
    expected = render(root, manifest)
    if manifest["schema"] == "mcp_protocol_run.v2":
        receipts.require(path == receipts.measure_note_path(root, manifest)
                         and path.read_bytes() == (expected + "\n").encode(),
                         "measure_note_projection")
    else:
        validate(path.read_text(), expected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--doc", type=Path)
    args = parser.parse_args()
    try:
        manifest = receipts.preflight(args.manifest, args.root, "MEASURE")
        validate_snapshot(args.doc or receipts.measure_note_path(args.root, manifest),
                          args.root, manifest)
    except receipts.ReceiptError as exc:
        print(f"MEASURE note rejected ({exc})", file=sys.stderr)
        return 1
    except OSError, KeyError, TypeError, ValueError:
        print("MEASURE note rejected (unreadable_or_malformed)", file=sys.stderr)
        return 1
    print("MEASURE note verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
