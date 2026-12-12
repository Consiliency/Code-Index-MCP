"""Project-local memory workarounds do not apply to unrelated Python modules."""

import os

import pytest

from mcp_server.dispatcher.dispatcher_enhanced import IndexResultStatus
from mcp_server.indexing.admission import exact_bounded_reason
from mcp_server.utils.grammar_cache import cached_grammars
from tests.test_qualified_symbols import _generation


@pytest.mark.parametrize("opt_in", [False, True])
def test_nonempty_package_keeps_chunks_unless_its_project_opts_in(tmp_path, monkeypatch, opt_in):
    if "python" not in cached_grammars() and os.getenv("MCP_REQUIRE_GRAMMARS") != "1":
        pytest.skip("Local Python grammar is unavailable")
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "tests/integration/__init__.py"
    source.parent.mkdir(parents=True)
    source.write_text("def run_pipeline():\n    # TODO verify output\n    return 'watchtower'\n")
    if opt_in:
        (tmp_path / ".mcp-index-bounded").write_text("code-index-mcp-v1\n")
    with _generation(tmp_path) as (dispatcher, ctx):
        result = dispatcher.index_file(ctx, source, do_semantic=False)
        assert result.status == IndexResultStatus.INDEXED, result.error
        store = ctx.sqlite_store
        assert store.get_symbol("run_pipeline")
        assert store.search_code_fts("watchtower")
        with store._get_connection() as conn:
            count = conn.execute("SELECT COUNT(*) FROM code_chunks").fetchone()[0]
        assert (count > 0) == (not opt_in)
        reason = exact_bounded_reason(source, tmp_path)
        assert bool(reason) == opt_in
        assert result.bounded_path_reason == reason
