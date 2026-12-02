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
    reason = {
        "native_invocation_not_authorized": "Native invocation authority is absent.",
        "client_version_unavailable": "The installed client version could not be verified.",
    }[client["reason"]]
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
            "supplied a deterministic provider. An independent process checked the real writer lock "
            "during the reindexes and summary fences and acquired it after release.",
            "",
            "The cancelled requests produced zero correlated responses through drain and a later "
            "successful call. Synchronous token suppression remains unexercised because "
            "these writers emitted no progress notifications.",
            "",
            f'Client pair: {client["client"]} {client["version"] or "(version unavailable)"} and the '
            f'whole-repository reindex of {client["reference"]}. Disposition: **{client["disposition"]}**.',
            f"{reason} Native July negotiation, token, timeout, status and full-operation duration "
            "remain unobserved. Observed client and indexer spend was $0.",
            f'Owner: {client["owner"]}. Next condition: authorize a fixture-only July status call '
            "and establish independent native status and deadline observations before full reindex.",
            END,
        ]
    )


def validate(note: str, expected: str) -> None:
    receipts.require(note.count(START) == note.count(END) == 1, "measure_note_delimiters")
    start, end = note.index(START), note.index(END) + len(END)
    receipts.require(note[start:end] == expected, "measure_note_projection")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--doc", type=Path, required=True)
    args = parser.parse_args()
    try:
        manifest = receipts.preflight(args.manifest, args.root, "MEASURE")
        validate(args.doc.read_text(), render(args.root, manifest))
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
