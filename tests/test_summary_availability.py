"""Unavailable summary writers must not suggest changing an unrelated setting."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcp_server.cli import tool_handlers
from mcp_server.health.repository_readiness import RepositoryReadiness, RepositoryReadinessState


@pytest.mark.parametrize("tool", ["summarize_sample", "write_summaries"])
@pytest.mark.parametrize("writer_present", [False, True])
async def test_summary_refusal_identifies_unavailable_component(tool, writer_present):
    store = Mock()
    ready = RepositoryReadiness(RepositoryReadinessState.READY, repository_id="demo")
    resolver = SimpleNamespace(
        classify=lambda _: ready, resolve=lambda _: SimpleNamespace(sqlite_store=store)
    )
    writer = SimpleNamespace(can_summarize=lambda: False) if writer_present else None
    response = await getattr(tool_handlers, "handle_" + tool)(
        arguments={"repository": "demo"},
        dispatcher=Mock(),
        repo_resolver=resolver,
        lazy_summarizer=writer,
    )
    payload = json.loads(response[0].text)
    assert payload["error"] == "Summarization not available"
    assert "API key" not in payload["details"]
    if writer_present:
        assert "sampling" in payload["details"] and "provider" in payload["details"]
    else:
        assert "writer" in payload["details"] and "runtime" in payload["details"]
    assert store.mock_calls == []
