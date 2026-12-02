"""MCPBASE baseline audit contract."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).parent.parent.parent
AUDIT = REPO / "docs" / "status" / "MCP_BASELINE_COMPATIBILITY_AUDIT.md"


def test_audit_records_frozen_mcp_baseline_facts():
    text = AUDIT.read_text(encoding="utf-8")

    for expected in (
        "`2025-11-25`",
        "`mcp==1.27.0`",
        "`python -m mcp_server.cli.stdio_runner`",
        "`mcp-index serve`",
        "not the repo's MCP Streamable HTTP transport",
    ):
        assert expected in text


def test_audit_records_stable_tool_names_and_no_argument_calls():
    text = AUDIT.read_text(encoding="utf-8")

    for tool_name in (
        "`symbol_lookup`",
        "`search_code`",
        "`get_status`",
        "`list_plugins`",
        "`reindex`",
        "`write_summaries`",
        "`summarize_sample`",
        "`handshake`",
        "`get_status({})`",
        "`list_plugins({})`",
    ):
        assert tool_name in text


def test_audit_records_downstream_phase_deferrals_only():
    text = AUDIT.read_text(encoding="utf-8")

    for phase in ("`MCPMETA`", "`MCPSTRUCT`", "`MCPTASKS`", "`MCPTRANSPORT`", "`MCPAUTH`"):
        assert phase in text

    assert re.search(r"does not change:", text, re.IGNORECASE)
    assert "`structuredContent`" in text


def test_v8_history_and_wire_evidence_scope():
    evaluation = REPO / "docs/status/MCP_COMPATIBILITY_EVALUATION.md"
    for historical in (AUDIT, evaluation):
        text = historical.read_text(encoding="utf-8")
        assert "2026-05-04" in text
        assert "phase-plans-v14.md" in text
    assert "Historical roadmap" in (REPO / "specs/phase-plans-v8.md").read_text(encoding="utf-8")
    support = (REPO / "docs/SUPPORT_MATRIX.md").read_text(encoding="utf-8")
    wire = evaluation.read_text(encoding="utf-8").split("## WIRE qualification,", 1)[1]
    wire = wire.split("\n## ", 1)[0]
    for observation in (
        "ed0e021a7fad988c3ced00ece5adbd618526b360",
        "f9983f9d7a48b9372c12f3874c526d68021192ce",
        "locked SDK's STDIO writer",
        "explicit nulls",
        "synthetic",
        "remote",
    ):
        assert observation in wire
    for boundary in (
        "installed-wheel STDIO",
        "synthetic",
        "advertises no July\n  Tasks extension",
        "Windows and macOS",
        "named-client behavior",
        "alternate SDK pins",
    ):
        assert boundary in support
