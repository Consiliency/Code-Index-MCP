"""SL-1 — Handler-level path sandbox tests.

Tests that search_code, symbol_lookup, and summarize_sample reject
repository/path args that lie outside MCP_ALLOWED_ROOTS and answer only with
files inside it, and that write_summaries (no path args) is unaffected.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _first_text(result) -> str:
    return result[0].text


def _parsed(result) -> dict:
    return json.loads(_first_text(result))


def _run(coro):
    return asyncio.run(coro)


def _mock_dispatcher():
    d = MagicMock()
    d.search.return_value = iter([])
    d.lookup.return_value = None
    return d


def _mock_resolver(ctx=None):
    r = MagicMock()
    r.resolve.return_value = ctx
    return r


# ---------------------------------------------------------------------------
# _looks_like_path unit tests
# ---------------------------------------------------------------------------


class TestLooksLikePath:
    def test_absolute_unix_path(self):
        from mcp_server.cli.tool_handlers import _looks_like_path

        assert _looks_like_path("/tmp/foo") is True

    def test_relative_with_separator(self):
        from mcp_server.cli.tool_handlers import _looks_like_path

        assert _looks_like_path("./foo") is True

    def test_windows_style_path(self):
        from mcp_server.cli.tool_handlers import _looks_like_path

        assert _looks_like_path("C:\\foo\\bar") is True

    def test_plain_repo_name(self):
        from mcp_server.cli.tool_handlers import _looks_like_path

        assert _looks_like_path("my-repo") is False

    def test_plain_repo_name_with_dots(self):
        from mcp_server.cli.tool_handlers import _looks_like_path

        assert _looks_like_path("my.repo.name") is False

    def test_empty_string(self):
        from mcp_server.cli.tool_handlers import _looks_like_path

        assert _looks_like_path("") is False

    def test_existing_filesystem_entity(self, tmp_path):
        from mcp_server.cli.tool_handlers import _looks_like_path

        # tmp_path exists and has '/' in it, so both conditions fire
        assert _looks_like_path(str(tmp_path)) is True

    def test_nonexistent_no_separator(self):
        from mcp_server.cli.tool_handlers import _looks_like_path

        # no separator, doesn't exist → False
        assert _looks_like_path("nonexistent-repo-xyz") is False

    def test_subdir_path(self):
        from mcp_server.cli.tool_handlers import _looks_like_path

        assert _looks_like_path("some/sub/dir") is True


class TestSelectorSandboxPrecedence:
    def test_exact_registered_name_wins_over_existing_relative_path(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import _repository_selector_path
        from mcp_server.health.repository_readiness import (
            RepositoryReadiness,
            RepositoryReadinessState,
        )

        registered = tmp_path / "allowed" / "registered"
        registered.mkdir(parents=True)
        collision = tmp_path / "registered-name"
        collision.mkdir()
        monkeypatch.chdir(tmp_path)
        readiness = RepositoryReadiness(
            state=RepositoryReadinessState.READY,
            repository_id="repo-id",
            repository_name="registered-name",
            registered_path=str(registered),
            requested_path=None,
        )

        assert _repository_selector_path("registered-name", readiness) is None

        path_readiness = RepositoryReadiness(
            state=RepositoryReadinessState.READY,
            repository_id="repo-id",
            repository_name="other-name",
            registered_path=str(registered),
            requested_path=str(collision),
        )
        assert _repository_selector_path("registered-name", path_readiness) == Path(
            "registered-name"
        )

    def test_exact_registered_name_bypasses_path_guard_for_all_repository_tools(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.cli import tool_handlers
        from mcp_server.health.repository_readiness import (
            RepositoryReadiness,
            RepositoryReadinessState,
        )

        registered = tmp_path / "allowed" / "repo"
        registered.mkdir(parents=True)
        collision = tmp_path / "registered-name"
        collision.mkdir()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(registered))
        readiness = RepositoryReadiness(
            state=RepositoryReadinessState.READY,
            repository_id="repo-id",
            repository_name="registered-name",
            registered_path=str(registered),
            requested_path=None,
            current_commit="abc",
            last_indexed_commit="abc",
        )
        ctx = SimpleNamespace(
            repo_id="repo-id",
            workspace_root=registered,
            sqlite_store=MagicMock(),
            registry_entry=SimpleNamespace(),
        )
        resolver = MagicMock()
        resolver.classify.return_value = readiness
        resolver.resolve.return_value = ctx
        dispatcher = _mock_dispatcher()

        symbol = _run(
            tool_handlers.handle_symbol_lookup(
                arguments={"symbol": "Missing", "repository": "registered-name"},
                dispatcher=dispatcher,
                repo_resolver=resolver,
            )
        )

        search_result = SimpleNamespace(
            results=[],
            semantic_requested=False,
            source_type=None,
            friction_categories=(),
            history_labels=(),
            history_repos=(),
            include_source_metadata=False,
            readiness=readiness.to_dict(),
            semantic_readiness=None,
            index_unavailable=None,
            code=None,
            message="No results found in index",
        )
        monkeypatch.setattr(
            tool_handlers,
            "execute_search_service",
            lambda **_kwargs: search_result,
        )
        search = _run(
            tool_handlers.handle_search_code(
                arguments={"query": "Missing", "repository": "registered-name"},
                dispatcher=dispatcher,
                repo_resolver=resolver,
            )
        )

        index_manager = MagicMock()
        index_manager.rebuild_repository_index.return_value = SimpleNamespace(
            action="full_index",
            files_processed=1,
            commit="abc",
            readiness={},
            semantic={},
        )
        reindex = _run(
            tool_handlers.handle_reindex(
                arguments={"repository": "registered-name"},
                dispatcher=dispatcher,
                repo_resolver=resolver,
                git_index_manager=index_manager,
            )
        )
        write_summaries = _run(
            tool_handlers.handle_write_summaries(
                arguments={"repository": "registered-name"},
                dispatcher=dispatcher,
                repo_resolver=resolver,
                lazy_summarizer=None,
            )
        )
        summarize_sample = _run(
            tool_handlers.handle_summarize_sample(
                arguments={"repository": "registered-name"},
                dispatcher=dispatcher,
                repo_resolver=resolver,
                lazy_summarizer=None,
            )
        )

        for result in (symbol, search, reindex, write_summaries, summarize_sample):
            assert "path_outside_allowed_roots" not in json.dumps(_parsed(result))


# ---------------------------------------------------------------------------
# search_code guard
# ---------------------------------------------------------------------------


class TestSearchCodePathSandbox:
    def test_rejects_path_outside_allowed_roots(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_search_code

        allowed = tmp_path / "allowed"
        allowed.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

        result = _run(
            handle_search_code(
                arguments={"query": "foo", "repository": str(outside)},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" in json.dumps(
            data
        ), f"Expected path_outside_allowed_roots in response; got: {data}"

    def test_accepts_path_inside_allowed_roots(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_search_code

        allowed = tmp_path / "allowed"
        allowed.mkdir()
        subdir = allowed / "sub"
        subdir.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

        result = _run(
            handle_search_code(
                arguments={"query": "foo", "repository": str(subdir)},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(
            data
        ), f"Should not reject path inside allowed roots; got: {data}"

    def test_accepts_path_inside_second_os_pathsep_root(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_search_code

        root_a = tmp_path / "repo-a"
        root_b = tmp_path / "repo-b"
        root_a.mkdir()
        root_b.mkdir()
        subdir = root_b / "sub"
        subdir.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", os.pathsep.join([str(root_a), str(root_b)]))

        result = _run(
            handle_search_code(
                arguments={"query": "foo", "repository": str(subdir)},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(
            data
        ), f"Should not reject path inside second allowed root; got: {data}"

    def test_repo_name_passes_through_guard(self, tmp_path, monkeypatch):
        """A plain repo name (no separator) must not be rejected by the path guard."""
        from mcp_server.cli.tool_handlers import handle_search_code

        # Narrow allowed roots to tmp_path — repo name has no separator so guard is bypassed
        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))

        result = _run(
            handle_search_code(
                arguments={"query": "foo", "repository": "registered-name"},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(
            data
        ), f"Repo name should bypass path guard; got: {data}"

    def test_no_repository_arg_bypasses_guard(self, tmp_path, monkeypatch):
        """No repository arg → guard not applicable (falls back to workspace root)."""
        from mcp_server.cli.tool_handlers import handle_search_code

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))

        result = _run(
            handle_search_code(
                arguments={"query": "foo"},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(data)


# ---------------------------------------------------------------------------
# symbol_lookup guard
# ---------------------------------------------------------------------------


class TestSymbolLookupPathSandbox:
    def test_rejects_path_outside_allowed_roots(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_symbol_lookup

        allowed = tmp_path / "allowed"
        allowed.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

        result = _run(
            handle_symbol_lookup(
                arguments={"symbol": "MyClass", "repository": str(outside)},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" in json.dumps(
            data
        ), f"Expected path_outside_allowed_roots in response; got: {data}"

    def test_accepts_path_inside_allowed_roots(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_symbol_lookup

        allowed = tmp_path / "allowed"
        allowed.mkdir()
        subdir = allowed / "sub"
        subdir.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

        result = _run(
            handle_symbol_lookup(
                arguments={"symbol": "MyClass", "repository": str(subdir)},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(data)

    def test_repo_name_passes_through_guard(self, tmp_path, monkeypatch):
        """A plain repo name bypasses the path guard."""
        from mcp_server.cli.tool_handlers import handle_symbol_lookup

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))

        result = _run(
            handle_symbol_lookup(
                arguments={"symbol": "MyClass", "repository": "registered-name"},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(data)

    def test_no_repository_arg_bypasses_guard(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_symbol_lookup

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))

        result = _run(
            handle_symbol_lookup(
                arguments={"symbol": "MyClass"},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(data)


# ---------------------------------------------------------------------------
# summarize_sample guard
# ---------------------------------------------------------------------------


class TestSummarizeSamplePathSandbox:
    def _make_lazy_summarizer(self):
        ls = MagicMock()
        ls.can_summarize.return_value = True
        ls._get_model_name.return_value = "test-model"
        return ls

    def _make_sqlite_store(self, db_path: Path):
        s = MagicMock()
        s.db_path = str(db_path)
        return s

    def test_rejects_path_outside_allowed_roots(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_summarize_sample

        allowed = tmp_path / "allowed"
        allowed.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

        db_file = tmp_path / "test.db"
        db_file.touch()

        result = _run(
            handle_summarize_sample(
                arguments={"paths": [str(outside / "file.py")]},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
                sqlite_store=self._make_sqlite_store(db_file),
                lazy_summarizer=self._make_lazy_summarizer(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" in json.dumps(
            data
        ), f"Expected path_outside_allowed_roots in response; got: {data}"

    def test_rejects_any_bad_path_in_list(self, tmp_path, monkeypatch):
        """Even one outside path in the list triggers rejection."""
        from mcp_server.cli.tool_handlers import handle_summarize_sample

        allowed = tmp_path / "allowed"
        allowed.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

        db_file = tmp_path / "test.db"
        db_file.touch()

        good_path = str(allowed / "good.py")
        bad_path = str(outside / "bad.py")

        result = _run(
            handle_summarize_sample(
                arguments={"paths": [good_path, bad_path]},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
                sqlite_store=self._make_sqlite_store(db_file),
                lazy_summarizer=self._make_lazy_summarizer(),
            )
        )
        data = _parsed(result)
        assert "path_outside_allowed_roots" in json.dumps(data)

    def test_accepts_paths_inside_allowed_roots(self, tmp_path, monkeypatch):
        """Paths within allowed roots pass the guard (downstream errors are fine)."""
        import sqlite3 as _sqlite3
        from unittest.mock import patch

        from mcp_server.cli.tool_handlers import handle_summarize_sample

        allowed = tmp_path / "allowed"
        allowed.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

        db_file = tmp_path / "test.db"
        db_file.touch()

        inside_path = str(allowed / "somefile.py")

        # Stub out sqlite3.connect so no real DB is needed — we only care that the
        # path guard does NOT trigger; downstream behavior is out of scope here.
        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.execute.return_value.fetchall.return_value = []

        with patch("sqlite3.connect", return_value=mock_conn):
            result = _run(
                handle_summarize_sample(
                    arguments={"paths": [inside_path]},
                    dispatcher=_mock_dispatcher(),
                    repo_resolver=_mock_resolver(),
                    sqlite_store=self._make_sqlite_store(db_file),
                    lazy_summarizer=self._make_lazy_summarizer(),
                )
            )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(data)

    def test_no_paths_arg_bypasses_guard(self, tmp_path, monkeypatch):
        """No paths arg → guard not applicable (random sample from DB)."""
        from unittest.mock import patch

        from mcp_server.cli.tool_handlers import handle_summarize_sample

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path / "narrow"))

        db_file = tmp_path / "test.db"
        db_file.touch()

        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.execute.return_value.fetchall.return_value = []

        with patch("sqlite3.connect", return_value=mock_conn):
            result = _run(
                handle_summarize_sample(
                    arguments={},
                    dispatcher=_mock_dispatcher(),
                    repo_resolver=_mock_resolver(),
                    sqlite_store=self._make_sqlite_store(db_file),
                    lazy_summarizer=self._make_lazy_summarizer(),
                )
            )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(data)


# ---------------------------------------------------------------------------
# reindex — unchanged (already guarded, just verify pass-through)
# ---------------------------------------------------------------------------


class TestReindexUnchanged:
    def test_reindex_still_guards_via_existing_mechanism(self, tmp_path, monkeypatch):
        """handle_reindex is already guarded; verify it still rejects outside paths."""
        from mcp_server.cli.tool_handlers import handle_reindex

        allowed = tmp_path / "allowed"
        allowed.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

        result = _run(
            handle_reindex(
                arguments={"path": str(outside)},
                dispatcher=_mock_dispatcher(),
                repo_resolver=_mock_resolver(),
            )
        )
        data = _parsed(result)
        assert data["code"] == "path_outside_allowed_roots"
        dumped = json.dumps(data).lower()
        assert "outside" in dumped or "allowed" in dumped

    def test_reindex_rejects_allowed_sibling_outside_selected_repo(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_reindex
        from mcp_server.health.repository_readiness import (
            RepositoryReadiness,
            RepositoryReadinessState,
        )

        repo = tmp_path / "repo"
        sibling = tmp_path / "sibling.py"
        repo.mkdir()
        sibling.write_text("pass\n", encoding="utf-8")
        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))

        ctx = SimpleNamespace(repo_id="repo-1", workspace_root=repo, sqlite_store=MagicMock())
        ready = RepositoryReadiness(
            state=RepositoryReadinessState.READY,
            repository_id="repo-1",
            repository_name="repo",
            registered_path=str(repo),
        )
        unregistered = RepositoryReadiness(
            state=RepositoryReadinessState.UNREGISTERED_REPOSITORY,
            requested_path=str(sibling),
        )
        resolver = MagicMock()
        resolver.classify.side_effect = lambda selector: (
            ready if selector == "repo" else unregistered
        )
        resolver.resolve.return_value = ctx
        dispatcher = _mock_dispatcher()

        result = _run(
            handle_reindex(
                arguments={"repository": "repo", "path": str(sibling)},
                dispatcher=dispatcher,
                repo_resolver=resolver,
            )
        )

        data = _parsed(result)
        assert data["code"] == "path_outside_selected_repository"
        assert data["mutation_performed"] is False
        dispatcher.index_file.assert_not_called()
        ctx.sqlite_store.store_file.assert_not_called()

    def test_reindex_rejects_symlink_escape_from_selected_repo(self, tmp_path, monkeypatch):
        from mcp_server.cli.tool_handlers import handle_reindex
        from mcp_server.health.repository_readiness import (
            RepositoryReadiness,
            RepositoryReadinessState,
        )

        repo = tmp_path / "repo"
        outside = tmp_path / "outside.py"
        repo.mkdir()
        outside.write_text("pass\n", encoding="utf-8")
        link = repo / "linked.py"
        link.symlink_to(outside)
        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))

        ctx = SimpleNamespace(repo_id="repo-1", workspace_root=repo, sqlite_store=MagicMock())
        ready = RepositoryReadiness(
            state=RepositoryReadinessState.READY,
            repository_id="repo-1",
            repository_name="repo",
            registered_path=str(repo),
        )
        resolver = MagicMock()
        resolver.classify.return_value = ready
        resolver.resolve.return_value = ctx
        dispatcher = _mock_dispatcher()

        result = _run(
            handle_reindex(
                arguments={"repository": "repo", "path": str(link)},
                dispatcher=dispatcher,
                repo_resolver=resolver,
            )
        )

        data = _parsed(result)
        assert data["code"] == "path_outside_selected_repository"
        assert data["path"] == str(outside)
        assert data["mutation_performed"] is False
        dispatcher.index_file.assert_not_called()
        ctx.sqlite_store.store_file.assert_not_called()


# ---------------------------------------------------------------------------
# write_summaries — no path args, must not be guarded
# ---------------------------------------------------------------------------


class TestWriteSummariesUnguarded:
    def test_write_summaries_not_rejected_by_path_guard(self, tmp_path, monkeypatch):
        """write_summaries has no path args — narrow MCP_ALLOWED_ROOTS must not block it."""
        from unittest.mock import patch

        from mcp_server.cli.tool_handlers import handle_write_summaries

        monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path / "narrow"))

        lazy_summarizer = MagicMock()
        lazy_summarizer.can_summarize.return_value = True
        lazy_summarizer._get_model_name.return_value = "test-model"

        db_file = tmp_path / "test.db"
        db_file.touch()
        sqlite_store = MagicMock()
        sqlite_store.db_path = str(db_file)

        mock_writer = MagicMock()
        mock_writer.process_scope = AsyncMock(
            return_value=SimpleNamespace(
                summaries_written=0,
                chunks_attempted=0,
                missing_chunk_ids=[],
            )
        )

        with (
            patch("mcp_server.cli.tool_handlers.handle_write_summaries.__module__"),
            patch(
                "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
                return_value=mock_writer,
            ),
        ):
            result = _run(
                handle_write_summaries(
                    arguments={"limit": 1},
                    dispatcher=_mock_dispatcher(),
                    repo_resolver=_mock_resolver(),
                    sqlite_store=sqlite_store,
                    lazy_summarizer=lazy_summarizer,
                )
            )
        data = _parsed(result)
        assert "path_outside_allowed_roots" not in json.dumps(
            data
        ), f"write_summaries should not be path-guarded; got: {data}"


def test_status_semantic_flags_require_usable_runtime_indexer():
    from mcp_server.cli.tool_handlers import handle_get_status
    from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher

    dispatcher = object.__new__(EnhancedDispatcher)
    dispatcher._semantic_enabled = True
    dispatcher._use_factory = True
    dispatcher._lazy_load = True
    dispatcher._enable_advanced = True
    dispatcher.get_statistics = MagicMock(
        return_value={
            "total_plugins": 0,
            "loaded_languages": [],
            "supported_languages": 0,
            "operations": {},
            "by_language": {},
        }
    )
    dispatcher.health_check = MagicMock(return_value={"status": "healthy"})
    dispatcher.get_runtime_feature_status = MagicMock(
        return_value={
            "semantic": {
                "status": "unavailable",
                "reason": "semantic_indexer_unavailable",
            }
        }
    )
    resolver = _mock_resolver(ctx=SimpleNamespace())
    resolver._registry = None

    payload = _parsed(
        _run(
            handle_get_status(
                arguments={},
                dispatcher=dispatcher,
                repo_resolver=resolver,
            )
        )
    )

    assert payload["features"]["semantic_search_configured"] is True
    assert payload["features"]["semantic_search_enabled"] is False
    assert payload["features"]["semantic_indexer_active"] is False


# ---------------------------------------------------------------------------
# Answers: MCP_ALLOWED_ROOTS also limits what a selected repository may show
# ---------------------------------------------------------------------------


@pytest.fixture(params=["path", "name", "id", "default"])
def selected(request, tmp_path, monkeypatch):
    """One repository, selected in every way a tool accepts; only ``open`` may be shown."""
    from mcp_server.health.repository_readiness import (
        RepositoryReadiness,
        RepositoryReadinessState,
    )

    root = tmp_path / "repo"
    for name in ("open", "closed"):
        (root / name).mkdir(parents=True)
        (root / name / "code.py").write_text("def thing(): ...\n", encoding="utf-8")
    # A path selector is itself checked, so it has to lie inside the roots.
    selector = {"path": str(root / "open"), "name": "repo", "id": "repo-id", "default": None}
    by_path = request.param in ("path", "default")
    readiness = RepositoryReadiness(
        state=RepositoryReadinessState.READY,
        repository_id="repo-id",
        repository_name="repo",
        registered_path=str(root),
        requested_path=str(root) if by_path else None,
        current_commit="abc",
        last_indexed_commit="abc",
    )
    store = MagicMock()
    store.db_path = str(tmp_path / "index.db")
    store.get_chunk_scheme_status.return_value = ("compatible", None, None)
    ctx = SimpleNamespace(
        repo_id="repo-id",
        workspace_root=root,
        sqlite_store=store,
        registry_entry=SimpleNamespace(),
    )
    resolver = MagicMock()
    resolver.classify.return_value = readiness
    resolver.resolve.return_value = ctx
    monkeypatch.delenv("MCP_ALLOWED_ROOTS", raising=False)
    # Without the setting, the fallback roots must not hide anything.
    monkeypatch.setenv("MCP_WORKSPACE_ROOT", str(tmp_path / "elsewhere"))
    repository = selector[request.param]
    return SimpleNamespace(
        arguments={"repository": repository} if repository else {},
        by_path=request.param == "path",
        root=root,
        store=store,
        resolver=resolver,
        dispatcher=_mock_dispatcher(),
        open=str(root / "open" / "code.py"),
        closed=str(root / "closed" / "code.py"),
        restrict=lambda: monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(root / "open")),
    )


def _hit(path: str, snippet: str) -> dict:
    return {"file": path, "line": 1, "snippet": snippet, "symbol": "thing"}


class TestAnswersStayInsideAllowedRoots:
    def _search(self, selected, **kwargs):
        from mcp_server.cli.tool_handlers import handle_search_code

        return _parsed(
            _run(
                handle_search_code(
                    arguments={"query": "thing", **selected.arguments},
                    dispatcher=selected.dispatcher,
                    repo_resolver=selected.resolver,
                    **kwargs,
                )
            )
        )

    def _lookup(self, selected):
        from mcp_server.cli.tool_handlers import handle_symbol_lookup

        return _parsed(
            _run(
                handle_symbol_lookup(
                    arguments={"symbol": "thing", **selected.arguments},
                    dispatcher=selected.dispatcher,
                    repo_resolver=selected.resolver,
                )
            )
        )

    @pytest.mark.parametrize("relative", [False, True])
    def test_search_code(self, selected, relative):
        closed = "closed/code.py" if relative else selected.closed
        opened = "open/code.py" if relative else selected.open
        selected.dispatcher.search.side_effect = lambda *a, **k: iter(
            [_hit(closed, "hidden"), _hit(opened, "shown")]
        )
        if not selected.by_path:  # Without roots, a path must lie in the workspace.
            assert [r["snippet"] for r in self._search(selected)] == ["hidden", "shown"]

        selected.restrict()
        assert [r["snippet"] for r in self._search(selected)] == ["shown"]

        selected.dispatcher.search.side_effect = lambda *a, **k: iter([_hit(closed, "hidden")])
        nothing = self._search(selected)
        assert nothing["results"] == []
        assert nothing["message"].startswith("No results found in index")
        assert "hidden" not in json.dumps(nothing)

    def test_search_code_summarizes_only_what_it_shows(self, selected):
        selected.dispatcher.search.side_effect = lambda *a, **k: iter(
            [_hit(selected.closed, "hidden"), _hit(selected.open, "shown")]
        )
        selected.store.find_chunk_at_line.side_effect = lambda path, line: {"chunk_hash": path}
        summarizer = MagicMock()
        summarizer.can_summarize.return_value = True
        selected.restrict()

        self._search(selected, sqlite_store=selected.store, lazy_summarizer=summarizer)

        queued = [call.args[0]["chunk_hash"] for call in summarizer.enqueue.call_args_list]
        assert queued == [selected.open]

    @pytest.mark.parametrize("relative", [False, True])
    def test_symbol_lookup(self, selected, relative):
        def define(path):
            selected.dispatcher.lookup.return_value = {
                "symbol": "thing",
                "kind": "function",
                "language": "python",
                "signature": "def thing()",
                "doc": "hidden",
                "defined_in": path,
                "line": 1,
                "span": (0, 5),
            }

        define("closed/code.py" if relative else selected.closed)
        if not selected.by_path:
            assert self._lookup(selected)["defined_in"] == selected.closed

        selected.restrict()
        answer = self._lookup(selected)
        assert answer["result"] == "not_found"
        assert "hidden" not in json.dumps(answer) and "closed" not in json.dumps(answer)

        define("open/code.py" if relative else selected.open)
        assert self._lookup(selected)["defined_in"] == selected.open

    @pytest.mark.parametrize("relative", [False, True])
    def test_summarize_sample_reads_only_the_allowed_roots(self, selected, monkeypatch, relative):
        import sqlite3

        from mcp_server.cli import tool_handlers
        from mcp_server.cli.tool_handlers import handle_summarize_sample
        from mcp_server.indexing import summarization
        from mcp_server.storage import sqlite_store

        with sqlite3.connect(selected.store.db_path) as conn:
            conn.executescript(
                "CREATE TABLE files (id INTEGER, path TEXT, language TEXT);"
                "CREATE TABLE symbols (id INTEGER, name TEXT);"
                "CREATE TABLE code_chunks (chunk_id, line_start, line_end, content, node_type,"
                " parent_chunk_id, language, symbol_id, file_id, chunk_index);"
            )
            closed = "closed/code.py" if relative else selected.closed
            opened = "open/code.py" if relative else selected.open
            rows = [(i, closed, "python") for i in range(1, 9)]
            conn.executemany("INSERT INTO files VALUES (?,?,?)", rows)
            conn.execute("INSERT INTO files VALUES (9, ?, 'python')", (opened,))
        monkeypatch.chdir(selected.root)
        read: list[str] = []

        class Summarizer:
            def __init__(self, **kwargs):
                pass

            async def summarize_file_chunks(self, *, file_path, **kwargs):
                read.append(file_path)
                raise RuntimeError

        monkeypatch.setattr(summarization, "FileBatchSummarizer", Summarizer)
        monkeypatch.setattr(sqlite_store, "assert_chunk_scheme_readable", lambda conn: None)
        writer = MagicMock()
        writer.can_summarize.return_value = True

        def sample(**arguments):
            read.clear()
            return _parsed(
                _run(
                    handle_summarize_sample(
                        arguments={**selected.arguments, **arguments},
                        dispatcher=selected.dispatcher,
                        repo_resolver=selected.resolver,
                        lazy_summarizer=writer,
                    )
                )
            )

        if not selected.by_path:
            assert sample(n=9)["files_processed"] == 9

        selected.restrict()
        # The one file that may be shown is found, however many others there are.
        answer = sample(n=1)
        assert read == [opened]
        assert [f["file_path"] for f in answer["files"]] == [opened]

        # No more files are read than were asked for, and none is checked in vain.
        with sqlite3.connect(selected.store.db_path) as conn:
            conn.executemany("INSERT INTO files VALUES (?, ?, 'python')", [(10, opened)] * 200)
        checked: list[str] = []
        check = tool_handlers.may_show
        monkeypatch.setattr(
            tool_handlers, "may_show", lambda path, *a: checked.append(path) or check(path, *a)
        )
        assert sample(n=2)["files_processed"] == 2
        assert read == [opened] * 2
        assert len(checked) < 100
        monkeypatch.setattr(tool_handlers, "may_show", check)

        if relative and not selected.by_path:
            # An allowed working directory does not open up a repository elsewhere.
            workspace = selected.root.parent / "workspace"
            (workspace / "closed").mkdir(parents=True)
            (workspace / "closed" / "code.py").write_text("pass\n", encoding="utf-8")
            monkeypatch.chdir(workspace)
            monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(workspace))
            assert sample(n=9)["files"] == []
            assert read == []


@pytest.mark.parametrize("roots", ["", "  "])
def test_empty_allowed_roots_hide_nothing(tmp_path, monkeypatch, roots):
    from mcp_server.security.path_allowlist import may_show

    monkeypatch.setenv("MCP_ALLOWED_ROOTS", roots)
    assert may_show("/anywhere/code.py", tmp_path)
    assert may_show("", tmp_path)


def test_a_link_out_of_the_allowed_roots_is_hidden(tmp_path, monkeypatch):
    from mcp_server.security.path_allowlist import may_show

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (tmp_path / "outside.py").write_text("x = 1\n", encoding="utf-8")
    (allowed / "link.py").symlink_to(tmp_path / "outside.py")
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(allowed))

    assert may_show("code.py", allowed)
    assert not may_show("link.py", allowed)
    assert not may_show("../outside.py", allowed)
    # An answer that does not say where it comes from cannot be checked.
    assert not may_show("", allowed)
    assert not may_show(None, allowed)
