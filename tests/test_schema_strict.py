"""Tests for strict schema compatibility and the retired --rebuild-on-schema-mismatch flag."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from mcp_server.storage.index_manager import IndexManager, IndexManifest
from mcp_server.storage.schema_errors import SchemaMismatchError

CURRENT_VERSION = "005"


def _make_candidate(schema_version: str, path: Path) -> dict:
    manifest = IndexManifest(
        schema_version=schema_version,
        embedding_model="test-model",
        creation_commit=None,
        content_hash="abc123",
    )
    return {"path": path, "manifest": manifest}


class TestDefaultStrict:
    """select_best_index raises SchemaMismatchError by default on mismatch."""

    def test_mismatch_raises(self, tmp_path):
        manager = IndexManager()
        stale_path = tmp_path / "stale.db"
        stale_path.touch()
        candidates = [_make_candidate("001", stale_path)]
        with pytest.raises(SchemaMismatchError) as exc_info:
            manager.select_best_index(
                candidates,
                requested_schema_version=CURRENT_VERSION,
            )
        err = exc_info.value
        assert err.expected == CURRENT_VERSION
        assert err.found == "001"
        assert str(stale_path) in str(err)

    def test_mismatch_str_contains_rebuild_hint(self, tmp_path):
        manager = IndexManager()
        stale_path = tmp_path / "stale.db"
        stale_path.touch()
        candidates = [_make_candidate("001", stale_path)]
        with pytest.raises(SchemaMismatchError) as exc_info:
            manager.select_best_index(
                candidates,
                requested_schema_version=CURRENT_VERSION,
            )
        msg = str(exc_info.value)
        assert "mcp-index repository sync --force-full" in msg
        assert "--rebuild-on-schema-mismatch" not in msg
        assert CURRENT_VERSION in msg
        assert "001" in msg
        assert "BREAKING-CHANGES.md" in msg

    def test_matched_schema_returns_path(self, tmp_path):
        manager = IndexManager()
        good_path = tmp_path / "good.db"
        good_path.touch()
        candidates = [_make_candidate(CURRENT_VERSION, good_path)]
        result = manager.select_best_index(
            candidates,
            requested_schema_version=CURRENT_VERSION,
        )
        assert result == good_path

    def test_no_candidates_returns_none(self):
        manager = IndexManager()
        result = manager.select_best_index([], requested_schema_version=CURRENT_VERSION)
        assert result is None


class TestSchemaMismatchError:
    """SchemaMismatchError interface contract."""

    def test_attributes(self, tmp_path):
        idx = tmp_path / "idx.db"
        err = SchemaMismatchError(expected="005", found="003", index_path=idx)
        assert err.expected == "005"
        assert err.found == "003"
        assert err.index_path == idx

    def test_str_contains_all_required_parts(self, tmp_path):
        idx = tmp_path / "idx.db"
        err = SchemaMismatchError(expected="005", found="003", index_path=idx)
        msg = str(err)
        assert "005" in msg
        assert "003" in msg
        assert str(idx) in msg
        assert "mcp-index repository sync --force-full" in msg
        assert "--rebuild-on-schema-mismatch" not in msg
        assert "BREAKING-CHANGES.md" in msg


class TestRebuildFlag:
    """--rebuild-on-schema-mismatch never worked; it is still accepted, and says so."""

    def test_stdio_has_rebuild_flag(self):
        from mcp_server.cli.server_commands import stdio

        param_names = [p.name for p in stdio.params]
        assert "rebuild_on_schema_mismatch" in param_names

    def test_serve_has_rebuild_flag(self):
        from mcp_server.cli.server_commands import serve

        param_names = [p.name for p in serve.params]
        assert "rebuild_on_schema_mismatch" in param_names

    @pytest.mark.parametrize("command", ["stdio", "serve"])
    def test_rebuild_flag_only_names_the_working_command(self, command, monkeypatch):
        """Existing client configurations with the flag must still start the server."""
        from mcp_server.cli import server_commands

        monkeypatch.delenv("MCP_REBUILD_ON_SCHEMA_MISMATCH", raising=False)
        with (
            patch("mcp_server.cli.stdio_runner.run") as run,
            patch("uvicorn.run") as uvicorn_run,
        ):
            result = CliRunner().invoke(
                getattr(server_commands, command), ["--rebuild-on-schema-mismatch"]
            )
        assert result.exit_code == 0, result.output
        (run if command == "stdio" else uvicorn_run).assert_called_once()
        # Standard output carries JSON-RPC for stdio.
        assert "mcp-index repository sync --force-full" in result.stderr
        assert "--rebuild-on-schema-mismatch" not in result.stdout
        assert "MCP_REBUILD_ON_SCHEMA_MISMATCH" not in os.environ
