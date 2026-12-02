"""Falsifiers for the exact receipt-to-note comparison."""

import pytest

from scripts.protocol_receipts import ReceiptError
from scripts.validate_mcp_measure_note import END, START, validate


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
