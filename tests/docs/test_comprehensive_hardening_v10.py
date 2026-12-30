"""Contract for the final comprehensive hardening v10 evidence record."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
STATUS = REPO / "docs" / "status" / "COMPREHENSIVE_HARDENING_V10.md"


def _text() -> str:
    return STATUS.read_text(encoding="utf-8")


def test_status_record_is_truthful_about_unpublished_version() -> None:
    text = _text()

    assert "1.3.1" in text
    assert "prepared" in text.lower()
    assert "unpublished" in text.lower()
    assert "no broad fleet indexing" in text.lower()
    assert "no external release dispatch" in text.lower()


def test_status_record_contains_no_secret_values() -> None:
    text = _text()

    for forbidden in (
        "JWT_SECRET_KEY=",
        "DEFAULT_ADMIN_PASSWORD=",
        "MCP_CLIENT_SECRET=",
        "Authorization: Bearer",
        "BEGIN PRIVATE KEY",
        "ghp_",
        "op://",
    ):
        assert forbidden not in text
