"""Falsifiers for the exact receipt-to-note comparison."""

import os
import time
from pathlib import Path

import pytest

from scripts import protocol_receipts as receipts
from scripts.protocol_receipts import ReceiptError
from scripts.validate_mcp_measure_note import END, START, render, validate


def test_measure_note_requires_ready_scoped_baseline(tmp_path) -> None:
    admitted = os.environ.get("MCP_PROTOCOL_RUN_MANIFEST")
    if admitted is None:
        pytest.skip("requires the captured MEASURE storage original")
    manifest = receipts.load(Path(admitted))
    root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
    assert "ready registration" in render(root, manifest)
    original = receipts.read_measure_storage(root, manifest)
    for node, (scope, _, _) in receipts.MEASURE_CASES.items():
        if scope == "scoped":
            original["cases"][node]["baseline"]["readiness"] = "stale_commit"
    tmp_path.chmod(0o700)
    receipts.publish(tmp_path / "storage.started", {})
    original["captured_ns"] = time.time_ns()
    receipts.publish(tmp_path / "july-storage.json", original)
    with pytest.raises(ReceiptError, match="^measure_scoped_readiness$"):
        render(tmp_path, manifest)


@pytest.mark.parametrize(
    "edited",
    [
        "adopt; owner: lead; selected: 0; staged: 1",
        "decline; owner: lead; selected: 0; staged: 1",
        "open; selected: 0; staged: 1",
        "open; owner: lead; selected: 1; staged: 0",
        "open; owner: lead; selected: 0; staged: 1; other claim",
    ],
    ids=("adopt", "decline", "missing_owner", "swapped_markers", "extra_claim"),
)
def test_measure_note_rejects_edited_claims(edited: str) -> None:
    expected = f"{START}\nopen; owner: lead; selected: 0; staged: 1\n{END}"
    validate("Historical content\n" + expected + "\nMore history\n", expected)
    with pytest.raises(ReceiptError, match="measure_note_projection"):
        validate(f"{START}\n{edited}\n{END}", expected)
