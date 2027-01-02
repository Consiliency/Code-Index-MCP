"""One file its plugin cannot parse must not block the index (Consiliency/Code-Index-MCP#208)."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from mcp_server import gateway
from mcp_server.artifacts.artifact_upload import IndexArtifactUploader
from mcp_server.cache import CacheManagerFactory, QueryResultCache
from mcp_server.cli import repository_commands
from mcp_server.cli.preflight_commands import run_preflight
from mcp_server.cli.tool_handlers import handle_reindex
from mcp_server.core import parse_failures
from mcp_server.core.parse_failures import (
    MAX_PARSE_FAILURES_PER_PLUGIN,
    parse_failure_reason,
    shown_names,
)
from mcp_server.health.repository_readiness import coverage_from_marker
from mcp_server.plugins import plugin_factory
from mcp_server.plugins.csharp_plugin.plugin import Plugin as CSharpPlugin
from mcp_server.plugins.generic_treesitter_plugin import GenericTreeSitterPlugin
from mcp_server.plugins.language_registry import LANGUAGE_CONFIGS
from mcp_server.plugins.python_plugin.plugin import Plugin as PythonPlugin
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
from mcp_server.sandbox.capabilities import CapabilitySet
from mcp_server.sandbox.supervisor import SandboxCallError, SandboxTimeout
from mcp_server.security import AuthManager, SecurityConfig, UserRole
from mcp_server.utils import grammar_cache
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo
from tests.test_embedding_provenance import _FakeProvenanceProvider
from tests.test_v13_data_storage import _build_semantic_fixture, runtime  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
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


def no_javalang(patch: pytest.MonkeyPatch) -> None:
    """Make this process take the ``java`` extra for missing."""
    installed = parse_failures.package_installed
    patch.setattr(
        parse_failures, "package_installed", lambda name: name != "javalang" and installed(name)
    )


def _allow_only(root: Path) -> None:
    """Set the roots while the ``server`` fixture runs.

    It restores the old value at its end. ``monkeypatch`` would undo this later, and so
    leave the server's own value behind for every test that follows.
    """
    os.environ["MCP_ALLOWED_ROOTS"] = str(root)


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


def test_a_long_markdown_file_does_not_block_the_index(server):
    """600 headings in 55 KB gave a result over the 16 MiB of a sandbox message (#228)."""
    sections = [f"## Release {n}\n\nAdds widget{n} and more." + " Text." * 9 for n in range(600)]
    same = ["## Notes\n\nNothing new."] * 2
    _commit(server.repo, {"long.md": "\n\n".join(["# History", *sections, *same])})

    result = server.sync()
    assert result.action == "full_index", result.error
    rows = _rows(server, "long.md")
    assert {"History", "Release 0", "Release 599", "Notes"} <= set(rows["symbols"])
    # Equal sections are stored once: a chunk is known by its text.
    assert rows["chunks"] == ["# History\n\n" + sections[0], *sections[1:], same[0]]

    found = server.call("symbol_lookup", symbol="Release 300")
    assert Path(found["defined_in"]).name == "long.md"
    (hit,) = server.call("search_code", query="widget300")
    assert Path(hit["file"]).name == "long.md"
    assert hit["snippet"].startswith("## Release 300\n")

    # An update reads the whole file again.
    _commit(server.repo, {"long.md": "\n\n".join(["# History", *sections[1:], *same])})
    result = server.sync()
    assert result.action == "incremental_update", result.error
    rows = _rows(server, "long.md")
    assert rows["chunks"] == ["# History\n\n" + sections[1], *sections[2:], same[0]]
    assert server.call("search_code", query="widget0")["results"] == []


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


def test_first_build_and_later_commits_and_repair(server, caplog):
    _commit(server.repo, {"deep.md": "# Deep\n" + NESTED})
    first = server.sync()
    assert first.action == "full_index", first.error
    assert first.degraded_languages is None
    assert _listed(first.readiness) == ["deep.md"]
    # `mcp-index repository sync` prints warnings of the build, as for a missing grammar.
    assert "1 file(s) could not be parsed: deep.md" in caplog.text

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
    parsed = []
    index_file = SandboxedPlugin.indexFile

    def record(self, path, content):
        parsed.append(Path(path).name)
        return index_file(self, path, content)

    with monkeypatch.context() as patched:
        patched.setattr(SandboxedPlugin, "indexFile", record)
        again = server.sync()
    assert parsed == ["deep.md"]
    assert again.action == "incremental_update" and _listed(again.readiness) == ["deep.md"]
    # It failed there too. Neither version starts another build, so two servers
    # of different versions do not take turns.
    assert server.sync().action == "up_to_date"
    monkeypatch.undo()
    assert server.manager.recoverable_degraded_languages(server.info()) == frozenset()


def test_a_parser_version_that_can_read_the_file_ends_the_notice(server, monkeypatch):
    _commit(server.repo, {"deep.md": "# Deep\n" + NESTED})
    assert _listed(server.sync().readiness) == ["deep.md"]
    monkeypatch.setattr(parse_failures, "parser_versions", lambda: "next")
    monkeypatch.setattr("mcp_server.storage.sqlite_store.parser_versions", lambda: "next")
    monkeypatch.setattr(SandboxedPlugin, "indexFile", _any_text)
    assert server.sync().readiness["coverage"] == {"state": "complete"}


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
    reason = "markdown_plugin could not parse 6 of its 8 files"
    assert reason in refused.error
    assert server.sync(force_full=True).action == "failed"
    # Next to the advice to build again, which alone would not help.
    answer = server.call("search_code", query="giraffe")
    assert answer["code"] == "index_unavailable" and reason in answer["remediation"]
    (row,) = server.call("get_status")["repositories"]
    assert reason in row["remediation"] and "onemore.md" not in row["remediation"]

    # A repair in the same commit as a new bad file makes room for it.
    _commit(server.repo, {"deep0.md": "# Fine\n"})
    result = server.sync()
    assert result.action == "full_index", result.error
    assert "onemore.md" in _listed(result.readiness)


def test_advice_after_a_refused_first_build_names_the_files_first(server, monkeypatch):
    """Another build alone would fail the same way."""
    _commit(server.repo, {f"deep{n}.md": f"# Deep {n}\n" + NESTED for n in range(6)})
    assert server.sync().action == server.sync(force_full=True).action == "failed"
    monkeypatch.chdir(server.repo)
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(server.manager.registry.registry_path))

    (row,) = server.call("get_status")["repositories"]
    assert (row["readiness"], row["rollout_status"]) == ("missing_index", "partial_index_failure")
    [preflight] = [c.command for c in run_preflight().checks if "readiness is" in c.message]
    for advice in (row["remediation"], row["rollout_remediation"], preflight):
        assert advice.startswith(
            "The last build stopped because markdown_plugin could not parse 6 of its 8 files"
        )
        change, _, build = advice.partition("Change these files or exclude them")
        assert "repository sync" in build and "repository sync" not in change

    _commit(server.repo, {"deep0.md": "# Fine\n"})
    assert server.sync().action == "full_index"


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


def test_deleting_the_last_good_file_of_a_plugin_does_not_block(server):
    _commit(server.repo, {"guide.md": "# A\n" + NESTED, "other.md": "# B\n" + NESTED})
    assert server.sync().action == "full_index"
    _commit(server.repo, {"good.md": None})
    result = server.sync()
    assert result.action == "incremental_update", result.error
    assert _listed(result.readiness) == ["guide.md", "other.md"]
    # Nor does any later build, also with a file under a new name.
    _git(server.repo, "mv", "other.md", "renamed.md")
    _commit(server.repo, {"new.py": "x = 1\n"})
    assert server.sync().action == "incremental_update"
    result = server.sync(force_full=True)
    assert result.action == "full_index", result.error
    assert _listed(result.readiness) == ["guide.md", "renamed.md"]


def test_html_and_css_share_the_limit_of_their_plugin():
    failures = [{"path": "a.html", "language": "html"}, {"path": "a.css", "language": "css"}]
    refuse = parse_failures.too_many_parse_failures
    refusal = refuse(failures, {"html": 1, "css": 1}, first_build=True)
    assert refusal and "html_css_plugin could not parse 2 of its 2" in refusal
    assert refuse(failures, {"html": 2, "css": 1}, first_build=True) is None
    assert refuse(failures, {"html": 1, "css": 1}, first_build=False) is None


def test_names_in_a_message_stay_on_one_line_and_short():
    assert shown_names(["a.md", "b\r\nc\u2028.md"]) == "a.md, b\\r\\nc\\u2028.md"
    assert shown_names([f"{n}.md" for n in range(7)]) == "0.md, 1.md, 2.md, 3.md, 4.md and 2 more"
    assert shown_names(["a.md"], total=3) == "a.md and 2 more"
    assert shown_names([], total=3) == ""
    assert len(shown_names(["x" * 5000])) < 120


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


def test_notice_names_only_files_inside_the_allowed_roots(server):
    (server.repo / "open").mkdir()
    (server.repo / "closed").mkdir()
    _commit(server.repo, {"open/a.md": "# A\n" + NESTED, "closed/b.md": "# B\n" + NESTED})
    assert server.sync().action == "full_index"
    _allow_only(server.repo / "open")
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
    assert answer["incomplete_file_count"] == 1 and "(guide.md)" in answer["note"]
    good = server.call("reindex", path=str(server.repo / "good.md"))
    assert good.get("mutation_performed") is True and "note" not in good
    assert _listed(server.call("search_code", query="nothinghere")) == ["guide.md"]


def test_scoped_reindex_names_no_file_outside_the_allowed_roots(server):
    for folder in ("open", "closed"):
        (server.repo / folder).mkdir()
    _commit(server.repo, {"open/a.md": "# A\n" + NESTED, "closed/hidden.md": "# B\n" + NESTED})
    assert server.sync().action == "full_index"
    _allow_only(server.repo / "open")

    def reindex() -> dict:
        # Chosen by name, the repository itself is not checked against the roots.
        # Without the index manager this is a scoped update of all its files.
        content = asyncio.run(
            handle_reindex(
                arguments={"repository": "repo"},
                dispatcher=server.manager.dispatcher,
                repo_resolver=server.manager.repo_resolver,
            )
        )
        answer = json.loads(content[0].text)
        assert answer.get("mode") == "merge", answer
        return answer

    answer = reindex()
    assert answer["incomplete_file_count"] == 2
    assert "(open/a.md and 1 more)" in answer["note"] and "hidden" not in json.dumps(answer)
    _allow_only(server.repo)
    assert "(closed/hidden.md, open/a.md)" in reindex()["note"]


def test_repository_commands_name_the_gap(server, monkeypatch):
    _commit(server.repo, {"deep.md": "# Deep\n" + NESTED})
    assert server.sync().action == "full_index"
    registry = server.manager.registry
    monkeypatch.setattr(repository_commands, "RepositoryRegistry", lambda: registry)
    monkeypatch.chdir(server.repo)

    def run(*command: str) -> str:
        # ``CliRunner`` has no output while pytest logs live.
        shown: list[str] = []
        with monkeypatch.context() as patched:
            patched.setattr("click.echo", lambda text="", **_options: shown.append(str(text)))
            result = CliRunner().invoke(repository_commands.repository, command)
        assert result.exit_code == 0, shown
        return "\n".join(shown)

    status = run("status")
    assert "Index coverage is degraded: 1 file(s) could not be parsed (deep.md)" in status
    assert "- deep.md (RecursionError)" in status
    assert "Publish artifacts" not in status and "not uploaded as an artifact" in status
    again = run("sync")
    assert "already up to date" in again and "could not be parsed (deep.md)" in again
    bulk = run("sync", "--all")
    assert "Already up to date" in bulk and "could not be parsed (deep.md)" in bulk

    _commit(server.repo, {"deep.md": "# Fine\n"})
    assert server.sync().readiness["coverage"] == {"state": "complete"}
    status = run("status")
    assert "coverage" not in status.lower() and "Publish artifacts" in status
    assert "could not be parsed" not in run("sync")
    assert "could not be parsed" not in run("sync", "--all")


def test_a_loaded_package_that_was_removed_is_missing(tmp_path, monkeypatch):
    """A server loads ``javalang`` itself, and ``find_spec`` then answers from memory."""
    package = tmp_path / "loadedextra"
    monkeypatch.setitem(plugin_factory.REQUIRED_PLUGIN_EXTRAS, "java", (package.name,))
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.delitem(sys.modules, package.name, raising=False)
    for _round in range(2):
        assert plugin_factory.PluginFactory._missing_required_extras("java") == (package.name,)
        package.mkdir(exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        assert plugin_factory.PluginFactory._missing_required_extras("java") == ()
        importlib.import_module(package.name)
        # Removing a package can leave its folder behind.
        (package / "__init__.py").unlink()
    assert package.name in sys.modules
    assert grammar_cache.unavailable_languages(["java"]) == {"java": (package.name,)}


@pytest.mark.parametrize(
    "missing, prefetch, extra",
    [(["rust"], True, False), (["javalang"], False, True), (["rust", "javalang"], True, True)],
)
def test_advice_names_what_is_missing_and_how_to_get_it(missing, prefetch, extra, monkeypatch):
    no_javalang(monkeypatch)
    advice = plugin_factory.PluginFactory.missing_advice(missing)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert any(need.startswith("javalang") for need in project["optional-dependencies"]["java"])
    assert ("`mcp-index grammars prefetch`" in advice) is prefetch
    assert ("`uv sync --locked --extra java`" in advice) is extra
    assert (f"`pip install '{project['name']}[java]'`" in advice) is extra
    marker = {"languages": {"java": {"grammars": missing, "deferred_files": 1}}}
    assert ("prefetch" in coverage_from_marker(marker)["remediation"]) is prefetch
    assert ("--extra java" in coverage_from_marker(marker)["remediation"]) is extra


def test_first_build_names_the_files_of_a_missing_extra(server, monkeypatch, caplog, tmp_path):
    """They were left out without a word (#233)."""
    no_javalang(monkeypatch)
    _commit(server.repo, {"Ledger.java": "class Ledger {}\n"})
    result = server.sync()
    assert result.action == "full_index", result.error
    assert result.readiness["coverage"]["missing_extras"] == ["javalang"]
    assert "1 in java (Ledger.java)" in caplog.text
    answer = server.call("symbol_lookup", symbol="Ledger")
    assert answer["result"] == "not_found"
    assert "files in java (1 file(s)) are not indexed" in answer["note"]
    (entry,) = server.call("get_status")["repositories"]
    assert entry["coverage"]["missing_extras"] == ["javalang"]
    with pytest.raises(ValueError, match=r"unavailable: java\). Install the `java` extra"):
        IndexArtifactUploader(repo="owner/repo").compress_indexes(
            tmp_path / "a.tar.gz",
            repo_path=server.repo,
            index_path=Path(server.info().index_path),
        )


def test_index_of_only_such_files_is_refused_with_the_advice(server, monkeypatch, caplog):
    no_javalang(monkeypatch)
    names = {path.name: None for path in server.repo.iterdir() if path.is_file()}
    _commit(server.repo, {**names, "Ledger.java": "class Ledger {}\n"})
    result = server.sync()
    assert result.action == "failed"
    assert "unavailable: javalang. Install the `java` extra" in result.error
    # Nothing was published, so nothing may say so.
    assert "degraded coverage" not in caplog.text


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


def test_no_paid_work_starts_in_a_first_build_with_a_broken_plugin(
    runtime, monkeypatch  # noqa: F811
):
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    _commit(runtime[0], {"good.go": "package a\nfunc Good() int { return 1 }\n"})
    embedded = []
    embed = _FakeProvenanceProvider.embed_with_provenance

    def record(self, texts, input_type="document"):
        embedded.extend(texts)
        return embed(self, texts, input_type)

    monkeypatch.setattr(PythonPlugin, "indexFile", _boom)
    monkeypatch.setattr(_FakeProvenanceProvider, "embed_with_provenance", record)
    # The fixture makes the first build and expects it to publish.
    with pytest.raises(AssertionError):
        _build_semantic_fixture(runtime, monkeypatch)
    error = runtime[1].get(runtime[2]).last_sync_error
    assert "python_plugin could not parse 2 of its 2 files" in error
    # Opening the vector store asks the model for one fixed text, but none of the source.
    assert not any("Good" in text for text in embedded)


def _boom(*_args, **_kwargs):
    raise RecursionError("maximum recursion depth exceeded")


def _no_memory(*_args, **_kwargs):
    raise MemoryError()


@pytest.mark.parametrize("bad", [MAX_PARSE_FAILURES_PER_PLUGIN, MAX_PARSE_FAILURES_PER_PLUGIN + 1])
def test_no_paid_work_starts_for_an_index_over_the_limit(runtime, monkeypatch, bad):  # noqa: F811
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    repo, _registry, repo_id, _store, manager = runtime
    _commit(repo, SEED)
    _build_semantic_fixture(runtime, monkeypatch)
    embedded = []
    embed = _FakeProvenanceProvider.embed_with_provenance
    index_file = PythonPlugin.indexFile

    def record(self, texts, input_type="document"):
        embedded.extend(texts)
        return embed(self, texts, input_type)

    def fail(self, path, content):
        return _boom() if "newsentinel" in content else index_file(self, path, content)

    monkeypatch.setattr(_FakeProvenanceProvider, "embed_with_provenance", record)
    monkeypatch.setattr(PythonPlugin, "indexFile", fail)
    _commit(
        repo,
        {
            **{f"bad{n}.py": "newsentinel = 1\n" for n in range(bad)},
            "ok.py": "def okfile():\n    return 1\n",
        },
    )
    result = manager.sync_repository_index(repo_id, force_full=True)

    over = bad > MAX_PARSE_FAILURES_PER_PLUGIN
    assert result.action == ("failed" if over else "full_index"), result.error
    assert any("okfile" in text for text in embedded) is not over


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
    assert "chunk_failure" not in plugin.indexFile(name, text)

    # These failures never failed a build, whatever the error is.
    for fail, reason in ((_boom, "RecursionError"), (_no_memory, "MemoryError")):
        monkeypatch.setattr(target, fail)
        shard = plugin.indexFile(name, text)
        assert shard["chunk_failure"] == reason and "parse_failure" not in shard
        assert "Kept" in [symbol["symbol"] for symbol in shard["symbols"]]


@pytest.mark.parametrize("fail_with", [_boom, _no_memory])
def test_files_without_chunks_are_listed_but_not_counted(server, monkeypatch, fail_with):
    """The host makes the chunks of most languages. A failure there never failed a build."""
    names = [f"kept{n}.go" for n in range(MAX_PARSE_FAILURES_PER_PLUGIN + 2)]
    _commit(server.repo, {name: "package a\nfunc Kept() int { return 1 }\n" for name in names})
    import chunker

    chunk_text = chunker.chunk_text

    def fail(text, language, **options):
        return fail_with() if "Kept" in text else chunk_text(text, language, **options)

    monkeypatch.setattr(chunker, "chunk_text", fail)
    result = server.sync()
    assert result.action == "full_index", result.error
    assert _listed(result.readiness) == names
    rows = _rows(server, names[0])
    assert rows["chunks"] == [] and rows["symbols"] and len(rows["text"]) == 1
    # An answer names the first few and counts the rest; the status names all.
    answer = server.call("symbol_lookup", symbol="NoSuchSymbol")
    assert answer["coverage"]["incomplete_file_count"] == len(names)
    assert _listed(answer) == _listed(answer["readiness"]) == names[:5]
    assert "kept4.go and 2 more" in answer["note"]
    (row,) = server.call("get_status")["repositories"]
    assert _listed(row) == names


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


@pytest.fixture
def http(server, monkeypatch):
    """GET routes of the gateway on the same repository, with its query cache."""
    config = SecurityConfig(jwt_secret_key="k" * 32, rate_limit_requests=10_000)
    auth = AuthManager(config)
    resolver = server.manager.repo_resolver
    cache = CacheManagerFactory.create_memory_cache()
    asyncio.run(cache.initialize())
    for name, value in {
        "auth_manager": auth,
        "security_config": config,
        "get_repo_ctx": lambda request: resolver.resolve_ready(server.repo),
        "repo_resolver": resolver,
        "query_cache": QueryResultCache(cache),
        "dispatcher": server.manager.dispatcher,
    }.items():
        monkeypatch.setattr(gateway, name, value)
    monkeypatch.setattr(gateway.app.state, "auth_manager", auth, raising=False)
    user = asyncio.run(
        auth.create_user("reader", "Account-Pass-123!", email="r@test.local", role=UserRole.ADMIN)
    )
    client = TestClient(gateway.app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {asyncio.run(auth.create_access_token(user))}"

    def get(route: str, **params):
        answer = client.get(route, params=params, headers={"Origin": "http://localhost:3000"})
        assert answer.status_code == 200, answer.text
        # A browser hides the header from a page unless it is exposed.
        assert answer.headers["Access-Control-Expose-Headers"] == "X-Index-Coverage"
        header = answer.headers.get("X-Index-Coverage")
        assert header is None or (header.isascii() and header.isprintable())
        return answer.json(), header and json.loads(header)

    yield get
    asyncio.run(cache.shutdown())


def test_http_answers_carry_the_notice_in_a_header(server, http):
    assert server.sync().action == "full_index"
    assert http("/search", q="giraffe")[1] is None

    odd = "caf\u00e9\nx-evil: 1\x7f.md"
    _commit(server.repo, {odd: "# Deep\nnewzebra\n" + NESTED})
    result = server.sync()
    assert _listed(result.readiness) == [odd], result.error
    expected = {"state": "degraded", "incomplete_file_count": 1, "incomplete_files": [odd]}
    for _cached in range(2):
        for mode in ("auto", "bm25"):
            hits, header = http("/search", q="giraffe", mode=mode)
            assert [Path(hit["file"]).name for hit in hits] == ["good.md"]
            assert header == expected
        assert http("/search", q="nothinghere") == ([], expected)
        found, header = http("/symbol", symbol="pad1")
        assert found["symbol"] == "pad1" and header == expected
        assert http("/symbol", symbol="NoSuchSymbol") == (None, expected)
        for query in ("giraffe", "nothinghere"):
            assert http("/graph/search", q=query)[1] == expected
    # The note of the tools keeps such a name on one line.
    note = server.call("search_code", query="nothinghere")["note"]
    assert "caf\u00e9\\nx-evil: 1\\x7f.md" in note and note.isprintable()


def test_http_header_names_a_missing_grammar_and_stays_short(server, http):
    assert server.sync().action == "full_index"
    marker = {
        "version": 1,
        "languages": {
            "java": {"grammars": ["javalang"], "deferred_files": 2},
            "rust": {"grammars": ["rust"], "deferred_files": 1},
        },
        "files": [
            {"path": f"open/{n}{'\u00e9' * 100}.md", "language": "markdown", "reason": "x"}
            for n in range(40)
        ],
    }

    def write(value: dict) -> None:
        with closing(sqlite3.connect(server.info().index_path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO index_config (config_key, config_value) VALUES (?, ?)",
                ("grammar_degradation", json.dumps(value)),
            )

    write(marker)
    header = http("/search", q="nothinghere")[1]
    assert header["unavailable_languages"] == ["java", "rust"] and header["deferred_files"] == 3
    assert header["missing_extras"] == ["javalang"]
    # So many long names do not fit; the count stays exact.
    assert header["incomplete_file_count"] == 40 and 0 < len(header["incomplete_files"]) < 5
    assert len(json.dumps(header)) <= 2000
    for entry in marker["files"]:
        entry["path"] = entry["path"].replace("\u00e9", "")
    write(marker)
    header = http("/search", q="nothinghere")[1]
    assert header["incomplete_files"] == [f"open/{n}.md" for n in range(5)]
    _allow_only(server.repo / "closed")
    header = http("/symbol", symbol="NoSuchSymbol")[1]
    assert header["incomplete_file_count"] == 40 and "incomplete_files" not in header
