"""One file its plugin cannot parse must not block the index (Consiliency/Code-Index-MCP#208)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.artifacts.artifact_upload import IndexArtifactUploader
from mcp_server.core import parse_failures
from mcp_server.core.parse_failures import MAX_PARSE_FAILURES_PER_PLUGIN, parse_failure_reason
from mcp_server.plugins.csharp_plugin.plugin import Plugin as CSharpPlugin
from mcp_server.plugins.generic_treesitter_plugin import GenericTreeSitterPlugin
from mcp_server.plugins.language_registry import LANGUAGE_CONFIGS
from mcp_server.plugins.python_plugin.plugin import Plugin as PythonPlugin
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
from mcp_server.sandbox.capabilities import CapabilitySet
from mcp_server.sandbox.supervisor import SandboxCallError, SandboxTimeout
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo
from tests.test_v13_data_storage import _build_semantic_fixture, runtime  # noqa: F401

NESTED = "\n" + ">" * 2000 + " deep\n"
#: More good files than any test changes, so that updates stay incremental.
SEED = {f"pad{n}.py": f"def pad{n}():\n    return {n}\n" for n in range(16)}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _commit(repo: Path, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        if text is None:
            (repo / name).unlink()
        else:
            (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A repository with a Markdown file, served by the real tools and sandbox workers."""
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    files = {**SEED, "guide.md": "# Guide\n\noldzebra text\n\n## Oldsection\n\nmore\n"}
    files["good.md"] = "# Good\n\nplain giraffe text\n"
    repo, repo_id = build_temp_repo(tmp_path, "repo", seed_files=files)
    with boot_test_server(tmp_path, [repo], seed_indexes=False) as handle:
        manager = handle.repo_resolver._index_manager
        try:
            yield SimpleNamespace(
                repo=repo,
                info=lambda: handle.registry.get(repo_id),
                manager=manager,
                sync=lambda **options: manager.sync_repository_index(repo_id, **options),
                call=lambda tool, **arguments: handle.call_tool(
                    tool, {"repository": str(repo), **arguments} if tool != "get_status" else {}
                ),
            )
        finally:
            handle.dispatcher.shutdown()
            handle.store_registry.shutdown()


def _rows(server, path: str) -> dict:
    with closing(sqlite3.connect(server.info().index_path)) as conn:

        def column(sql: str) -> list:
            join = " JOIN files f ON f.id = t.file_id WHERE f.relative_path = ?"
            return [row[0] for row in conn.execute(sql + join, (path,))]

        return {
            "symbols": column("SELECT t.name FROM symbols t"),
            "chunks": column("SELECT t.content FROM code_chunks t"),
            "text": column("SELECT t.content FROM fts_code t"),
        }


def _listed(answer: dict) -> list[str]:
    coverage = answer.get("coverage") or {}
    return [entry["file"] for entry in coverage.get("incomplete_files", [])]


def test_nested_markdown_does_not_block_the_index(server):
    assert server.sync().action == "full_index"
    _commit(server.repo, {"guide.md": "# Newtitle\n\nnewzebra text\n\n## Newsection\n" + NESTED})

    result = server.sync()

    assert result.action == "incremental_update", result.error
    # The text and headings are current, and nothing of the old content is left.
    rows = _rows(server, "guide.md")
    assert {"Newtitle", "Newsection"} <= set(rows["symbols"])
    assert not {"Guide", "Oldsection"} & set(rows["symbols"])
    assert rows["chunks"] == []
    assert len(rows["text"]) == 1 and "newzebra" in rows["text"][0]
    assert "oldzebra" not in rows["text"][0]

    # Every answer says so: with hits, without hits, for a found and a missing symbol.
    hit = server.call("search_code", query="newzebra")
    assert [Path(item["file"]).name for item in hit["results"]] == ["guide.md"]
    miss = server.call("search_code", query="oldzebra")
    assert miss["results"] == []
    found = server.call("symbol_lookup", symbol="pad1")
    assert Path(found["defined_in"]).name == "pad1.py"
    missing = server.call("symbol_lookup", symbol="NoSuchSymbol")
    assert missing["result"] == "not_found"
    for answer in (hit, miss, found, missing):
        assert _listed(answer) == ["guide.md"]
        assert answer["coverage"]["state"] == "degraded"
        assert "guide.md" in answer["note"] and "grammar" not in answer["note"]

    status = server.call("get_status")
    (row,) = status["repositories"]
    assert row["coverage_status"] == "degraded" and _listed(row) == ["guide.md"]
    assert row["coverage"]["incomplete_files"][0]["reason"] == "RecursionError"
    # No grammar is missing.
    assert status["grammars"]["repositories_degraded"] == []


def test_first_build_and_later_commits_and_repair(server):
    _commit(server.repo, {"deep.md": "# Deep\n" + NESTED})
    first = server.sync()
    assert first.action == "full_index", first.error
    assert first.degraded_languages is None
    assert _listed(first.readiness) == ["deep.md"]

    # A later commit publishes, and keeps the notice.
    _commit(server.repo, {"new.py": "def later():\n    return 1\n"})
    second = server.sync()
    assert second.action == "incremental_update", second.error
    assert _listed(second.readiness) == ["deep.md"]
    assert server.call("symbol_lookup", symbol="later")["line"] == 1

    # A rename keeps it under the new name, an unchanged commit does not repeat it.
    _git(server.repo, "mv", "deep.md", "moved.md")
    _commit(server.repo, {})
    assert _listed(server.sync().readiness) == ["moved.md"]
    assert server.sync().action == "up_to_date"

    _commit(server.repo, {"moved.md": "# Deep\n\nrepaired text\n"})
    repaired = server.sync()
    assert repaired.action == "incremental_update", repaired.error
    assert repaired.readiness["coverage"] == {"state": "complete"}
    assert _rows(server, "moved.md")["chunks"]
    # The plain result list is back.
    assert isinstance(server.call("search_code", query="repaired"), list)


@pytest.mark.parametrize("ending", ["delete", "full rebuild"])
def test_notice_ends_without_an_edit_of_the_file(server, monkeypatch, ending):
    _commit(server.repo, {"deep.md": "# Deep\n" + NESTED})
    assert _listed(server.sync().readiness) == ["deep.md"]
    if ending == "delete":
        _commit(server.repo, {"deep.md": None})
        result = server.sync()
    else:
        assert _listed(server.sync(force_full=True).readiness) == ["deep.md"]
        monkeypatch.setattr(SandboxedPlugin, "indexFile", _any_text)
        result = server.sync(force_full=True)
    assert result.readiness["coverage"] == {"state": "complete"}, result.error


def _any_text(_self, path, _content):
    return {"file": str(path), "symbols": [], "chunks": [], "language": "markdown"}


def test_another_parser_version_tries_the_file_again_once(server, monkeypatch):
    _commit(server.repo, {"deep.md": "# Deep\n" + NESTED})
    assert _listed(server.sync().readiness) == ["deep.md"]
    assert server.manager.recoverable_degraded_languages(server.info()) == frozenset()

    monkeypatch.setattr(parse_failures, "parser_versions", lambda: "next")
    monkeypatch.setattr("mcp_server.storage.sqlite_store.parser_versions", lambda: "next")
    assert server.manager.recoverable_degraded_languages(server.info()) == {"markdown"}
    again = server.sync()
    assert again.action == "incremental_update" and _listed(again.readiness) == ["deep.md"]
    # It failed there too. Neither version starts another build, so two servers
    # of different versions do not take turns.
    assert server.sync().action == "up_to_date"
    monkeypatch.undo()
    assert server.manager.recoverable_degraded_languages(server.info()) == frozenset()


def test_limit_counts_the_whole_index(server):
    nested = {f"deep{n}.md": f"# Deep {n}\n" + NESTED for n in range(MAX_PARSE_FAILURES_PER_PLUGIN)}
    _commit(server.repo, nested)
    result = server.sync()
    assert result.action == "full_index", result.error
    assert len(_listed(result.readiness)) == MAX_PARSE_FAILURES_PER_PLUGIN

    # One more, in an update of its own.
    _commit(server.repo, {"onemore.md": "# One more\n" + NESTED})
    refused = server.sync()
    assert refused.action == "failed"
    assert "markdown_plugin could not parse 6 of its 8 files" in refused.error
    assert server.sync(force_full=True).action == "failed"

    # A repair in the same commit as a new bad file makes room for it.
    _commit(server.repo, {"deep0.md": "# Fine\n"})
    result = server.sync()
    assert result.action == "full_index", result.error
    assert "onemore.md" in _listed(result.readiness)


def test_plugin_that_fails_on_all_of_several_files_fails_the_build(server):
    _commit(server.repo, {"guide.md": "# A\n" + NESTED, "good.md": "# B\n" + NESTED})
    result = server.sync()
    assert result.action == "failed"
    assert "2 of its 2 files" in result.error
    # The only file of its plugin is one odd file, not a broken plugin.
    _commit(server.repo, {"good.md": None})
    result = server.sync()
    assert result.action == "full_index", result.error
    assert _listed(result.readiness) == ["guide.md"]


def test_html_and_css_share_the_limit_of_their_plugin():
    failures = [{"path": "a.html", "language": "html"}, {"path": "a.css", "language": "css"}]
    refusal = parse_failures.too_many_parse_failures(failures, {"html": 1, "css": 1})
    assert refusal and "html_css_plugin could not parse 2 of its 2" in refusal
    assert parse_failures.too_many_parse_failures(failures, {"html": 2, "css": 1}) is None


def _wrapped_disk_error() -> Exception:
    error = ValueError("bad table")
    error.__cause__ = OSError(5, "Input/output error")
    return error


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("Operation exceeded 20 seconds; worker drained"),
        SandboxCallError({"type": "ProtocolError", "message": "response too large"}),
        SandboxCallError({"type": "MemoryError", "message": ""}),
        # An error the worker did not classify is not guessed at from its name.
        SandboxCallError({"type": "ValueError", "message": "sandbox transport failed"}),
        OSError(28, "No space left on device"),
        ImportError("no such parser"),
        RuntimeError("unknown"),
        KeyboardInterrupt(),
        _wrapped_disk_error(),
    ],
    ids=lambda error: f"{type(error).__name__}-{str(error)[:24]}",
)
def test_other_failures_are_not_parse_failures(error):
    assert parse_failure_reason(error) is None


@pytest.mark.parametrize(
    "error",
    [
        SandboxTimeout("Sandbox request deadline exceeded"),
        SandboxCallError({"type": "WorkerExited", "message": "worker output closed"}),
        MemoryError(),
        sqlite3.OperationalError("disk I/O error"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_other_failures_still_fail_the_build(server, monkeypatch, error):
    assert server.sync().action == "full_index"
    before = server.info().index_generation
    index_file = SandboxedPlugin.indexFile

    def fail(self, path, content):
        if Path(path).name == "guide.md":
            raise error
        return index_file(self, path, content)

    monkeypatch.setattr(SandboxedPlugin, "indexFile", fail)
    _commit(server.repo, {"guide.md": "# Changed\n"})
    assert server.sync().action == "failed"
    assert server.sync(force_full=True).action == "failed"
    assert server.info().index_generation == before


def test_storage_error_while_the_text_is_stored_fails_the_build(server, monkeypatch):
    """The tolerated part is the plugin call, not what is done with its result."""
    assert server.sync().action == "full_index"
    store = "mcp_server.storage.sqlite_store.SQLiteStore.store_file"

    def disk_full(self, *args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store, disk_full)
    _commit(server.repo, {"guide.md": "# Deep\n" + NESTED})
    assert server.sync().action == "failed"


@pytest.mark.parametrize(
    "content, reason",
    [
        ("nested", "RecursionError"),
        ("value", "ValueError"),
        ("memory", None),
        ("disk", None),
        ("disk behind value", None),
        ("import", None),
        ("exit", None),
        ("slow", None),
        ("unserializable", None),
    ],
)
def test_real_worker_tells_parse_failures_from_others(content, reason):
    caps = CapabilitySet(
        fs_read=(Path(__file__).resolve().parents[1],), fs_write=(), env_allow=frozenset()
    )
    plugin = SandboxedPlugin("tests.fixtures.failing_plugin", caps, gh_cmd=sys.executable)
    try:
        payload = {"path": "x", "content": content}
        with pytest.raises((SandboxCallError, SandboxTimeout)) as raised:
            plugin._supervisor.call("indexFile", payload, timeout=2 if content == "slow" else 30)
        assert parse_failure_reason(raised.value) == reason
        # The next file gets a worker again.
        assert plugin.indexFile("y", "")["file"] == "y"
    finally:
        plugin.close()


def test_notice_names_only_files_inside_the_allowed_roots(server, monkeypatch):
    (server.repo / "open").mkdir()
    (server.repo / "closed").mkdir()
    _commit(server.repo, {"open/a.md": "# A\n" + NESTED, "closed/b.md": "# B\n" + NESTED})
    assert server.sync().action == "full_index"
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(server.repo / "open"))
    answers = [
        server.call("search_code", query="nothinghere", repository="repo"),
        server.call("symbol_lookup", symbol="NoSuchSymbol", repository="repo"),
        server.call("get_status"),
    ]
    for answer in answers:
        assert "open/a.md" in json.dumps(answer) and "closed" not in json.dumps(answer)
    assert answers[0]["coverage"]["incomplete_file_count"] == 2


def test_index_with_an_unparsed_file_is_not_shared(server, tmp_path):
    _commit(server.repo, {"deep.md": "# Deep\n" + NESTED})
    assert server.sync().action == "full_index"
    archive = tmp_path / "archive.tar.gz"
    with pytest.raises(ValueError, match="could not be parsed: deep.md"):
        IndexArtifactUploader(repo="owner/repo").compress_indexes(
            archive, repo_path=server.repo, index_path=Path(server.info().index_path)
        )
    assert not archive.exists()


def test_reindex_of_one_file_keeps_the_notice(server):
    assert server.sync().action == "full_index"
    _commit(server.repo, {"guide.md": "# Deep\n" + NESTED})
    assert _listed(server.sync().readiness) == ["guide.md"]
    answer = server.call("reindex", path=str(server.repo / "guide.md"))
    assert answer.get("mutation_performed") is True, answer
    assert _listed(server.call("search_code", query="nothinghere")) == ["guide.md"]


def test_old_summaries_and_vectors_of_the_file_are_dropped(runtime, monkeypatch):  # noqa: F811
    # Without the sandbox the plugin runs in this process, where it can be patched.
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    repo, registry, repo_id, _store, manager = runtime
    _commit(repo, SEED)
    _build_semantic_fixture(runtime, monkeypatch)

    def points() -> dict[str, int]:
        with closing(sqlite3.connect(registry.get(repo_id).index_path)) as conn:
            return dict(
                conn.execute(
                    "SELECT f.relative_path, COUNT(p.point_id) FROM semantic_points p "
                    "JOIN code_chunks c ON c.chunk_id = p.chunk_id "
                    "JOIN files f ON f.id = c.file_id GROUP BY 1"
                )
            )

    def total() -> int:
        with closing(sqlite3.connect(registry.get(repo_id).index_path)) as conn:
            return conn.execute("SELECT COUNT(*) FROM semantic_points").fetchone()[0]

    before, before_total = points(), total()
    assert before["hello.py"] >= 1
    index_file = PythonPlugin.indexFile

    def fail(self, path, content):
        if "newsentinel" in content:
            raise RecursionError("maximum recursion depth exceeded")
        return index_file(self, path, content)

    monkeypatch.setattr(PythonPlugin, "indexFile", fail)
    _commit(repo, {"hello.py": "newsentinel = 1\n"})
    result = manager.sync_repository_index(repo_id)

    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete is None
    assert _listed(result.readiness) == ["hello.py"]
    after = points()
    assert "hello.py" not in after
    assert after == {path: count for path, count in before.items() if path != "hello.py"}
    assert total() < before_total


def _boom(*_args, **_kwargs):
    raise RecursionError("maximum recursion depth exceeded")


def _no_memory(*_args, **_kwargs):
    raise MemoryError()


@pytest.mark.parametrize("kind", ["generic", "csharp"])
def test_plugins_that_go_on_after_a_failure_report_it(monkeypatch, kind):
    if kind == "generic":
        target = "mcp_server.plugins.generic_treesitter_plugin.chunk_text"
        plugin = GenericTreeSitterPlugin({**LANGUAGE_CONFIGS["go"]})
        name, text = "a.go", "package a\nfunc Kept() int { return 1 }\n"
    else:
        target = "mcp_server.plugins.csharp_plugin.plugin.Plugin._extract_type_symbols"
        plugin = CSharpPlugin()
        name, text = "a.cs", "class Kept { }\n"
    assert "parse_failure" not in plugin.indexFile(name, text)

    monkeypatch.setattr(target, _boom)
    shard = plugin.indexFile(name, text)
    assert shard["parse_failure"] == "RecursionError"
    assert "Kept" in [symbol["symbol"] for symbol in shard["symbols"]]

    monkeypatch.setattr(target, _no_memory)
    with pytest.raises(MemoryError):
        plugin.indexFile(name, text)


def test_file_without_chunks_is_listed(server, monkeypatch):
    """The host makes the chunks of most languages. It used to ignore a failure there."""
    _commit(
        server.repo,
        {"a.go": "package a\nfunc Kept() int { return 1 }\n", "b.go": "package a\n// marker\n"},
    )
    import chunker

    chunk_text = chunker.chunk_text

    def fail(text, language, **options):
        return _boom() if "Kept" in text else chunk_text(text, language, **options)

    monkeypatch.setattr(chunker, "chunk_text", fail)
    result = server.sync()
    assert result.action == "full_index", result.error
    assert _listed(result.readiness) == ["a.go"]
    rows = _rows(server, "a.go")
    assert rows["chunks"] == [] and rows["symbols"] and len(rows["text"]) == 1


def test_marker_of_an_unknown_form_is_not_read_as_complete(server):
    _commit(server.repo, {"deep.md": "# Deep\n" + NESTED})
    assert server.sync().action == "full_index"
    index = Path(server.info().index_path)
    broken = json.dumps({"version": 1, "languages": {}, "files": [{"path": 3}]})
    with closing(sqlite3.connect(index)) as conn, conn:
        conn.execute(
            "UPDATE index_config SET config_value = ? WHERE config_key = 'grammar_degradation'",
            (broken,),
        )
    os.utime(index)
    answer = server.call("search_code", query="nothinghere")
    assert answer["coverage"]["state"] == "degraded" and answer["coverage"]["unreadable"] is True
