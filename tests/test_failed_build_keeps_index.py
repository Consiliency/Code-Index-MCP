"""A build that fails on one file leaves the previous index in service."""

import asyncio
import importlib
import json
import os
import signal
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from mcp.types import TaskMetadata

from mcp_server.cli.preflight_commands import run_preflight
from mcp_server.cli.stdio_runner import _build_tool_list
from mcp_server.cli.task_reindex import run_reindex_task
from mcp_server.cli.tool_handlers import _build_repositories, handle_reindex
from mcp_server.client import IndexItClient
from mcp_server.client_types import ClientSearchOptions
from mcp_server.core.parse_failures import MAX_PARSE_FAILURES_PER_PLUGIN
from mcp_server.dispatcher.simple_dispatcher import SimpleDispatcher
from mcp_server.health.repo_status import build_health_row
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadinessState,
    readiness_snapshot_context,
)
from mcp_server.plugins.python_plugin.plugin import Plugin as PythonPlugin
from mcp_server.storage.git_index_manager import (
    GitAwareIndexManager,
    RebuildShutdownRequested,
)
from mcp_server.storage.mcp_task_registry import MCPTaskRegistry
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.store_registry import UPDATE_CANCELLED
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git

# The package exports a lock object under the module's own name.
owner_records = importlib.import_module("mcp_server.indexing.lock_registry")
readiness_module = importlib.import_module("mcp_server.health.repository_readiness")
READY = RepositoryReadinessState.READY
STALE = RepositoryReadinessState.STALE_COMMIT
MISSING = RepositoryReadinessState.MISSING_PROVENANCE
SEED = {f"stable{number}.py": f"stable_{number} = {number}\n" for number in range(8)}


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A repository behind the real tools, with a parser that raises on ``BOOM``."""
    # In-process plugins, so that the test can break one of them.
    # A kind of error that is not taken for a problem of the file's content (#208).
    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    parse = PythonPlugin.indexFile

    def raising(self, path, content):
        if "BOOM" in content:
            raise RuntimeError("synthetic parser fault")
        return parse(self, path, content)

    monkeypatch.setattr(PythonPlugin, "indexFile", raising)
    repo, repo_id = build_temp_repo(tmp_path, "badfile", seed_files=SEED)
    with boot_test_server(tmp_path, [repo], seed_indexes=False) as server:
        live = SimpleNamespace(repo=repo, repo_id=repo_id, server=server)
        live.manager = GitAwareIndexManager(
            server.registry, server.dispatcher, server.repo_resolver, server.store_registry
        )
        live.info = lambda: RepositoryRegistry(server.registry.registry_path).get(repo_id)
        live.state = lambda: ReadinessClassifier.classify_registered(live.info()).state

        def commit(name, text):
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(text)
            git(repo, "add", name)
            git(repo, "commit", "-m", name)

        def search(word):
            hits = server.call_tool(
                "search_code", {"repository": str(repo), "query": word, "semantic": False}
            )
            return {Path(hit["file"]).name for hit in hits} if isinstance(hits, list) else hits

        live.commit, live.search = commit, search
        yield live


def _build(live):
    built = live.manager.sync_repository_index(live.repo_id)
    assert (built.action, built.error) == ("full_index", None)
    assert live.search("stable_3") == {"stable3.py"}
    return live.info()


def _build_twice(live):
    """Index two commits; return the live file and a copy of the older index."""
    old = _build(live)
    copy = Path(old.index_path).with_name("older-copy.db")
    with closing(sqlite3.connect(old.index_path)) as source, closing(sqlite3.connect(copy)) as to:
        source.backup(to)
    live.commit("newest.py", "newest_marker = 1\n")
    assert live.manager.sync_repository_index(live.repo_id).action == "incremental_update"
    assert live.search("newest_marker") == {"newest.py"}
    return Path(live.info().index_path), copy


class Killed(BaseException):
    """Stands in for SIGKILL: neither the fence nor the record is cleaned up."""


def _rebuild(live, patch, step):
    """Run ``step`` once a forced rebuild has indexed every file."""

    def checkpoint(stage):
        if stage == "before_replacement":
            step()

    with patch.context() as once:
        once.setattr(live.manager, "_rebuild_checkpoint", checkpoint)
        return live.manager.sync_repository_index(live.repo_id, force_full=True)


def _raising(error):
    def step(*_args, **_kwargs):
        raise error

    return step


def _kill_a_build(live, patch):
    with patch.context() as once:
        once.setattr("mcp_server.storage.git_index_manager.clear_rebuild_owner", lambda *_: None)
        with pytest.raises(Killed):
            _rebuild(live, patch, _raising(Killed()))
    patch.setattr(owner_records, "_pid_alive", lambda _pid: False)
    assert live.info().staleness_reason == "index_publication_pending"


def _assert_refused(live):
    assert live.state() == MISSING
    # The older copy does not have the symbol, and must not get to say so.
    assert live.search("newest_marker")["code"] == "index_unavailable"


def _assert_names_the_file(live, result):
    assert result.action == "failed"
    for text in (result.error, live.info().last_sync_error):
        assert "bad.py" in text and "synthetic parser fault" in text


def test_first_build_that_fails_publishes_nothing(live):
    live.commit("bad.py", "BOOM = 1\n")
    result = live.manager.sync_repository_index(live.repo_id)
    _assert_names_the_file(live, result)
    assert not result.previous_generation_serving
    assert live.state() not in {READY, STALE}
    assert live.search("stable_3")["code"] == "index_unavailable"

    live.commit("bad.py", "fixed = 1\n")
    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"
    assert live.search("fixed") == {"bad.py"}


def test_failed_update_leaves_the_index_at_its_commit(live):
    before = _build(live)
    live.commit("bad.py", "BOOM = 1\n")
    result = live.manager.sync_repository_index(live.repo_id)
    _assert_names_the_file(live, result)
    assert result.previous_generation_serving and result.failure_recorded
    after = live.info()
    assert after.index_generation == before.index_generation
    assert after.staleness_reason == "partial_index_failure"
    # As before the update was tried: the index is older than HEAD, not unproven.
    assert live.state() == STALE
    assert live.search("stable_3")["readiness"]["state"] == "stale_commit"

    # A second failure, now of a full build, changes nothing.
    _assert_names_the_file(live, live.manager.sync_repository_index(live.repo_id))
    assert live.state() == STALE

    git(live.repo, "reset", "--hard", "HEAD~1")
    assert live.state() == READY
    assert live.search("stable_3") == {"stable3.py"}

    live.commit("bad.py", "fixed = 1\n")
    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"
    assert live.info().staleness_reason is None
    assert live.search("fixed") == {"bad.py"}


def _fail_a_rebuild(live, monkeypatch):
    """Rebuild the indexed commit with a parser that now refuses one of its files."""
    before = _build(live)
    parse = PythonPlugin.indexFile

    def raising(self, path, content):
        if "stable_3" in content:
            raise RuntimeError("synthetic parser fault")
        return parse(self, path, content)

    with monkeypatch.context() as patch:
        patch.setattr(PythonPlugin, "indexFile", raising)
        result = live.manager.sync_repository_index(live.repo_id, force_full=True)
    assert result.action == "failed" and result.previous_generation_serving
    assert "stable3.py" in result.error and "synthetic parser fault" in result.error
    assert live.info().index_generation == before.index_generation


def test_failed_rebuild_keeps_search_and_shows_the_failure(live, monkeypatch):
    _fail_a_rebuild(live, monkeypatch)
    assert live.search("stable_3") == {"stable3.py"}
    # No build runs, so summaries may still be written into this index.
    resolver = live.server.repo_resolver
    assert resolver.accepts_writes(resolver.resolve_ready(live.repo))
    rows = live.server.call_tool("get_status", {})["repositories"]
    row = next(row for row in rows if row["repo_id"] == live.repo_id)
    assert row["ready"] is True
    assert row["staleness_reason"] == row["rollout_status"] == "partial_index_failure"
    assert "previous index stays in service" in row["rollout_remediation"]

    # The failure is not forgotten: the next sync builds the commit again.
    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"
    assert live.info().staleness_reason is None


KEPT = "The previous index was not changed and stays in service."
REPLACED = "Index file replaced outside generation publication"


def _reindex(live, scope):
    """Call the tool as the server does, for the ``repository``, a ``file`` or a ``folder``."""
    target = {"file": live.repo / "part" / "inner.py", "folder": live.repo / "part"}
    [answer] = asyncio.run(
        handle_reindex(
            arguments={"path": str(target.get(scope, live.repo))},
            dispatcher=live.server.dispatcher,
            repo_resolver=live.server.repo_resolver,
            git_index_manager=live.manager,
        )
    )
    payload = json.loads(answer.text)
    _assert_fits_the_reindex_schema(payload)
    return payload


def _hint(live):
    """What a `reindex` of one file answers while the index needs a full build."""
    answer = _reindex(live, "file")
    assert answer["code"] == "full_rebuild_required"
    return answer["hint"]


def _break_the_parser(patch, step=lambda: None, error=RuntimeError):
    """Fail every file; an ``error`` about the content is tolerated for a few (#208)."""

    def broken(*_args):
        step()
        raise error("synthetic parser fault")

    patch.setattr(PythonPlugin, "indexFile", broken)


def _start_from(live, start):
    """Build an index with ``part/inner.py``, then bring it into the state ``start``."""
    live.commit("part/inner.py", "inner_marker = 1\n")
    _build(live)
    if start == "outdated":
        live.commit("newest.py", "newest_marker = 1\n")
    elif start == "replaced":
        _replace_the_index(live)
        assert live.state() == READY  # Nobody has compared the file with a record yet.
        live.search("stable_3")
    return live.info()


def _replace_the_index(live):
    """Put a copy with another content in place of the index file."""
    database = Path(live.info().index_path)
    copy = database.with_name("copy.db")
    copy.write_bytes(database.read_bytes())
    with closing(sqlite3.connect(copy)) as connection:
        connection.execute("UPDATE files SET language = 'synthetic'")
        connection.commit()
    copy.replace(database)


def _status_row(live):
    rows = live.server.call_tool("get_status", {})["repositories"]
    return next(row for row in rows if row["repo_id"] == live.repo_id)


def _assert_kept(live, before):
    assert live.state() == READY
    assert live.info().index_generation == before.index_generation
    assert live.search("stable_3") == {"stable3.py"}
    row = _status_row(live)
    assert row["ready"] is True
    assert row["staleness_reason"] == row["rollout_status"] == "partial_index_failure"
    assert "previous index stays in service" in row["rollout_remediation"]


@pytest.mark.parametrize("scope", ["repository", "file", "folder"])
def test_failed_reindex_keeps_a_ready_index(live, monkeypatch, scope):
    before = _start_from(live, "ready")
    with monkeypatch.context() as patch:
        _break_the_parser(patch)
        answer = _reindex(live, scope)
    assert (answer["error"], answer["code"]) == ("Reindex failed", "reindex_failed")
    assert answer["cause"] == "partial_index_failure"
    assert answer["generation_published"] is False
    assert answer["details"].endswith(KEPT)
    _assert_kept(live, before)
    error = live.info().last_sync_error
    # The same redacted text as after a sync: the file and the cause, no local folder.
    assert "synthetic parser fault" in error and ".py: " in error
    assert "inner.py" in error or scope == "repository"
    assert str(live.repo.parent) not in error and "staging" not in error

    # A build that succeeds settles it; so does the same call again.
    assert "error" not in _reindex(live, scope)
    assert live.info().staleness_reason is None and live.state() == READY


@pytest.mark.parametrize("start, state", [("outdated", STALE), ("replaced", MISSING)])
def test_failed_reindex_does_not_revive_an_index_that_was_not_ready(
    live, monkeypatch, start, state
):
    _start_from(live, start)
    assert live.state() == state
    for scope in ("file", "folder"):
        assert _reindex(live, scope)["code"] == "full_rebuild_required"
    with monkeypatch.context() as patch:
        _break_the_parser(patch)
        answer = _reindex(live, "repository")
    assert answer["cause"] == "partial_index_failure"
    assert "stays in service" not in answer["details"]
    assert answer["details"].endswith(
        "it does not match the current checkout."
        if start == "outdated"
        else "No index is in service until a full rebuild succeeds."
    )
    assert live.state() == state
    assert live.search("stable_3")["code"] == "index_unavailable"
    row = _status_row(live)
    assert (row["ready"], row["staleness_reason"]) == (False, "partial_index_failure")

    assert "error" not in _reindex(live, "repository")
    assert live.search("stable_3") == {"stable3.py"}


@pytest.mark.parametrize("change", ["replaced", "damaged"])
@pytest.mark.parametrize("scope", ["repository", "file", "folder"])
def test_failed_reindex_refuses_an_index_file_that_changed_meanwhile(
    live, monkeypatch, scope, change
):
    _start_from(live, "ready")
    database = Path(live.info().index_path)
    changes = []

    def change_once():
        if not changes:
            changes.append(change)
            if change == "replaced":
                _replace_the_index(live)
            else:
                database.write_bytes(b"not an index" * 1000)

    with monkeypatch.context() as patch:
        _break_the_parser(patch, change_once)
        answer = _reindex(live, scope)
    assert changes and answer["code"] == "reindex_failed"
    assert "previous index" not in answer["details"]
    assert live.state() not in {READY, STALE}
    assert live.search("stable_3")["code"] == "index_unavailable"
    assert REPLACED in live.info().last_sync_error
    assert _status_row(live)["staleness_reason"] == "partial_index_failure"


async def _run_task(live, scope, monkeypatch, step=lambda: None, *, cancel=True):
    """Run a task and, unless told otherwise, cancel it as soon as its staged work begins."""
    tasks = MCPTaskRegistry()
    task = SimpleNamespace(is_cancelled=False)
    task.request_cancellation = lambda: setattr(task, "is_cancelled", True)
    task.task_id = (await tasks.create_task(TaskMetadata(), owner=live)).task_id
    resolver = live.server.repo_resolver
    context = resolver.resolve_ready(live.repo)
    dispatcher = live.server.dispatcher
    for name in ("index_file", "index_directory"):

        def cancel_first(*args, _run=getattr(dispatcher, name), **kwargs):
            step()
            if cancel:
                task.request_cancellation()
            return _run(*args, **kwargs)

        monkeypatch.setattr(dispatcher, name, cancel_first)
    target = live.repo / "part" / ("inner.py" if scope == "file" else "")
    result = await run_reindex_task(
        task=task,
        registry=tasks,
        dispatcher=dispatcher,
        ctx=context,
        active_store=context.sqlite_store,
        target_path=target,
        requested_path=str(target),
        repo_resolver=resolver,
    )
    _assert_fits_the_reindex_schema(result.structured_content)
    return result.structured_content


def test_failed_reindex_does_not_vouch_for_a_file_damaged_in_place(live, monkeypatch):
    """The file still names its generation, but its readiness check refuses it."""
    _start_from(live, "ready")

    def drop_a_table():
        with closing(sqlite3.connect(live.info().index_path)) as connection:
            connection.execute("DROP TABLE files")
            connection.commit()
        raise ValueError("synthetic parser fault")

    with monkeypatch.context() as patch:
        patch.setattr(live.manager, "_full_index", lambda *_a, **_k: drop_a_table())
        answer = _reindex(live, "repository")
    assert "previous index" not in answer["details"]
    assert live.state() not in {READY, STALE}
    assert live.search("stable_3")["code"] == "index_unavailable"


@pytest.mark.parametrize("replaced", [False, True])
@pytest.mark.parametrize("scope", ["file", "folder"])
def test_cancelled_reindex_task_keeps_only_an_untouched_index(live, monkeypatch, scope, replaced):
    before = _start_from(live, "ready")
    step = (lambda: _replace_the_index(live)) if replaced else (lambda: None)
    with monkeypatch.context() as patch:
        answer = asyncio.run(_run_task(live, scope, patch, step))
    assert answer["cancelled"] is True and answer["generation_published"] is False
    assert answer["cause"] == "partial_index_failure"
    assert answer["merge_note"].endswith(KEPT) is not replaced
    if replaced:
        _assert_refused_everywhere(live)
        assert REPLACED in live.info().last_sync_error
    else:
        _assert_kept(live, before)
        assert live.info().last_sync_error == UPDATE_CANCELLED
        advice = _status_row(live)["rollout_remediation"]
        assert "The last build was cancelled" in advice
        assert "failed" not in advice and "fix the cause" not in advice


@pytest.mark.parametrize("scope", ["file", "folder"])
def test_failed_reindex_task_says_that_the_index_stays_in_service(live, monkeypatch, scope):
    before = _start_from(live, "ready")
    with monkeypatch.context() as patch:
        _break_the_parser(patch)
        answer = asyncio.run(_run_task(live, scope, patch, cancel=False))
    assert (answer["error"], answer["code"]) == ("Reindex failed", "reindex_failed")
    assert answer["details"].endswith(KEPT)
    _assert_kept(live, before)
    assert "The last build failed" in _status_row(live)["rollout_remediation"]


@pytest.mark.parametrize("end", ["interrupt", "exit"])
@pytest.mark.parametrize("scope", ["repository", "file"])
def test_interrupt_right_after_publication_keeps_the_new_index(live, monkeypatch, scope, end):
    before = _start_from(live, "ready")
    target = live.repo / "part" / "inner.py" if scope == "file" else None

    def end_the_process(*_args, **_kwargs):
        if end == "exit":
            raise SystemExit(1)
        signal.raise_signal(signal.SIGINT)

    registry_path = live.server.registry.registry_path
    with IndexItClient(workspace_root=live.repo, registry_path=registry_path) as client:
        with monkeypatch.context() as patch:
            patch.setattr(GitAwareIndexManager, "_prune_superseded_generations", end_the_process)
            with pytest.raises(SystemExit if end == "exit" else KeyboardInterrupt):
                client.reindex(path=target)
    after = live.info()
    assert after.index_generation != before.index_generation
    assert (after.staleness_reason, after.last_sync_error) == (None, None)
    assert live.state() == READY
    assert live.search("stable_3") == {"stable3.py"}


def _start_degraded(live, patch, odd=1):
    """An index at the current commit in which the parser gave up on ``odd`` files."""
    parse = PythonPlugin.indexFile

    def give_up(self, path, content):
        if "ODD" in content:
            raise ValueError("synthetic parser fault")
        return parse(self, path, content)

    patch.setattr(PythonPlugin, "indexFile", give_up)
    names = [f"part/odd{number}.py" for number in range(odd)]
    for name in names:
        live.commit(name, "ODD = 1\n")
    live.commit("part/inner.py", "inner_marker = 1\n")
    built = live.manager.sync_repository_index(live.repo_id)
    assert built.action == "full_index", built.error
    _assert_serves_degraded(live, names)
    return live.info(), names


def _assert_serves_degraded(live, names):
    """Search works, and its answers and the status say which files are incomplete."""
    assert live.state() == READY
    for word, files in (("stable_3", {"stable3.py"}), ("nothinghere", set())):
        answer = live.search(word)
        assert {Path(hit["file"]).name for hit in answer["results"]} == files
        assert f"{len(names)} file(s) could not be parsed ({names[0]}" in answer["note"]
        _assert_names(answer["coverage"], names)
    _assert_names(_status_row(live)["coverage"], names)


def _assert_names(coverage, names):
    assert coverage["state"] == "degraded"
    assert [entry["file"] for entry in coverage["incomplete_files"]] == names


@pytest.mark.parametrize(
    "end, scope",
    [
        ("failed", "repository"),
        ("failed", "file"),
        ("failed", "folder"),
        ("cancelled", "file"),
        ("cancelled", "folder"),
    ],
)
def test_degraded_index_stays_in_service_after_a_reindex_that_ends(live, monkeypatch, end, scope):
    before, names = _start_degraded(live, monkeypatch)
    with monkeypatch.context() as patch:
        if end == "failed":
            _break_the_parser(patch)
            answer = _reindex(live, scope)
        else:
            answer = asyncio.run(_run_task(live, scope, patch))
    assert answer["generation_published"] is False
    assert answer["details" if end == "failed" else "merge_note"].endswith(KEPT)
    # What it says of the kept index is true: unchanged, and not complete.
    if scope == "repository":
        _assert_names(answer["readiness"]["coverage"], names)
    assert "complete" not in json.dumps(answer).replace("incomplete", "")

    assert live.info().index_generation == before.index_generation
    _assert_serves_degraded(live, names)
    row = _status_row(live)
    assert (row["ready"], row["staleness_reason"]) == (True, "partial_index_failure")
    assert f"The last build {'failed' if end == 'failed' else 'was cancelled'}" in (
        row["rollout_remediation"]
    )
    # The next build settles the failure, not the gap.
    assert "error" not in _reindex(live, scope)
    assert live.info().staleness_reason is None
    _assert_serves_degraded(live, names)


@pytest.mark.parametrize("scope", ["repository", "file", "folder"])
def test_reindex_over_the_limit_keeps_a_current_index(live, monkeypatch, scope):
    before, names = _start_degraded(live, monkeypatch, odd=MAX_PARSE_FAILURES_PER_PLUGIN)
    with monkeypatch.context() as patch:
        _break_the_parser(patch, error=ValueError)
        answer = _reindex(live, scope)
    assert answer["code"] == "reindex_failed" and answer["details"].endswith(KEPT)
    assert live.info().index_generation == before.index_generation
    _assert_serves_degraded(live, names)
    # The advice says why, because another build would be refused as well.
    advice = _status_row(live)["rollout_remediation"]
    assert "previous index stays in service" in advice
    assert "python_plugin could not parse" in advice and "at most 5" in advice


def test_reindex_over_the_limit_does_not_serve_an_outdated_index(live, monkeypatch):
    before, _names = _start_degraded(live, monkeypatch, odd=MAX_PARSE_FAILURES_PER_PLUGIN)
    live.commit("part/onemore.py", "ODD = 1\n")
    answer = _reindex(live, "repository")
    assert answer["details"].endswith("it does not match the current checkout.")
    assert live.info().index_generation == before.index_generation
    assert live.state() == STALE
    refusal = live.search("stable_3")
    row = _status_row(live)
    assert refusal["code"] == "index_unavailable" and row["ready"] is False
    for advice in (answer["readiness"]["remediation"], refusal["remediation"], row["remediation"]):
        assert "python_plugin could not parse 6 of its 15 files" in advice
    assert "python_plugin could not parse 6 of its 15 files" in row["rollout_remediation"]


@pytest.mark.parametrize("task", [False, True])
@pytest.mark.parametrize("scope", ["file", "folder"])
def test_scoped_reindex_names_a_file_that_cannot_be_parsed(live, monkeypatch, scope, task):
    _start_from(live, "ready")
    with monkeypatch.context() as patch:
        _break_the_parser(patch, error=ValueError)
        if task:
            answer = asyncio.run(_run_task(live, scope, patch, cancel=False))
        else:
            answer = _reindex(live, scope)
    assert answer.get("error") is None and answer["mutation_performed"] is True
    assert answer["incomplete_file_count"] == 1
    assert "1 file(s) could not be parsed (part/inner.py)" in answer["note"]
    _assert_serves_degraded(live, ["part/inner.py"])


@pytest.mark.parametrize("scope", ["repository", "file"])
def test_interrupt_right_after_publishing_a_degraded_index_keeps_it(live, monkeypatch, scope):
    before, names = _start_degraded(live, monkeypatch)
    target = live.repo / names[0] if scope == "file" else None
    registry_path = live.server.registry.registry_path
    with IndexItClient(workspace_root=live.repo, registry_path=registry_path) as client:
        with monkeypatch.context() as patch:
            patch.setattr(
                GitAwareIndexManager, "_prune_superseded_generations", _raising(KeyboardInterrupt())
            )
            with pytest.raises(KeyboardInterrupt):
                client.reindex(path=target)
    after = live.info()
    assert after.index_generation != before.index_generation
    assert (after.staleness_reason, after.last_sync_error) == (None, None)
    _assert_serves_degraded(live, names)


def test_failed_rebuild_of_a_damaged_index_does_not_call_it_replaced(live, monkeypatch):
    """Nobody knows which file was the healthy one, so nothing can be said about it."""
    _start_from(live, "ready")
    live.server.store_registry.close(live.repo_id)
    with closing(sqlite3.connect(live.info().index_path)) as connection:
        connection.execute("DROP TABLE files")
        connection.commit()
    ReadinessClassifier.clear_index_inspection_cache()
    assert live.state() not in {READY, STALE}
    result = _rebuild(live, monkeypatch, _raising(ValueError("synthetic parser fault")))
    assert result.action == "failed" and result.failure_recorded
    for text in (result.error, live.info().last_sync_error):
        assert REPLACED not in text


def _assert_refused_everywhere(live):
    assert live.state() == MISSING
    assert live.search("stable_3")["code"] == "index_unavailable"
    assert _status_row(live)["staleness_reason"] == "partial_index_failure"


@pytest.mark.parametrize("start", ["ready", "outdated", "replaced"])
def test_stopped_reindex_leaves_the_index_as_it_was(live, monkeypatch, start):
    """A whole repository has no task to cancel; the server that runs it can be stopped."""
    _start_from(live, start)
    state = live.state()
    with monkeypatch.context() as patch:
        patch.setattr(live.manager, "_full_index", _stopped)
        answer = _reindex(live, "repository")
    assert answer["code"] == "reindex_failed"
    assert answer["details"].endswith(KEPT) is (start == "ready")
    assert live.state() == state
    assert "RebuildShutdownRequested" in live.info().last_sync_error
    if start == "ready":
        assert live.search("stable_3") == {"stable3.py"}
        assert live.info().staleness_reason is None
    else:
        assert live.search("stable_3")["code"] == "index_unavailable"


def _stopped(*_args, **_kwargs):
    raise RebuildShutdownRequested("synthetic")


@pytest.mark.parametrize("noticed", [False, True])
@pytest.mark.parametrize("end", ["failed", "stopped", "interrupted"])
def test_last_sync_error_names_an_index_file_replaced_during_the_build(
    live, monkeypatch, end, noticed
):
    database, copy = _build_twice(live)
    error = {
        "failed": ValueError("synthetic parser fault"),
        "stopped": RebuildShutdownRequested("synthetic"),
        "interrupted": KeyboardInterrupt(),
    }[end]

    def replace_and_end():
        copy.replace(database)
        if noticed:
            live.search("newest_marker")
        raise error

    if end == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            _rebuild(live, monkeypatch, replace_and_end)
    else:
        result = _rebuild(live, monkeypatch, replace_and_end)
        assert REPLACED in result.error
        assert not result.previous_generation_serving
    text = live.info().last_sync_error
    assert text.startswith(REPLACED)
    assert type(error).__name__ in text or "synthetic parser fault" in text
    _assert_refused(live)


def test_index_replaced_after_a_failed_build_is_refused(live, monkeypatch):
    _fail_a_rebuild(live, monkeypatch)
    database = Path(live.info().index_path)
    copy = database.with_name("copy.db")
    copy.write_bytes(database.read_bytes())
    copy.replace(database)
    assert live.state() == MISSING


@pytest.mark.parametrize("damage", ["missing", "torn", "other generation"])
def test_failed_build_without_a_matching_record_is_refused(live, monkeypatch, damage):
    _fail_a_rebuild(live, monkeypatch)
    record = live.repo / ".mcp-index" / "rebuild-owner.json"
    if damage == "missing":
        record.unlink()
    elif damage == "torn":
        record.write_text(record.read_text()[:-5])
    else:
        record.write_text(
            json.dumps({**json.loads(record.read_text()), "published_generation": "other"})
        )
    assert live.state() == MISSING
    assert live.search("stable_3")["code"] == "index_unavailable"


def test_interrupted_text_build_keeps_the_index(live, monkeypatch):
    _build(live)

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(live.manager, "_full_index", interrupt)
        with pytest.raises(KeyboardInterrupt):
            live.manager.sync_repository_index(live.repo_id, force_full=True)
    assert live.state() == READY
    assert live.search("stable_3") == {"stable3.py"}


@pytest.mark.parametrize("when", ["before", "during", "during, and noticed", "same inode"])
def test_index_replaced_around_a_failed_build_is_refused(live, monkeypatch, when):
    """An older copy put in place of the index is not the index the build left alone."""
    database, copy = _build_twice(live)

    def replace():
        if when == "same inode":  # File systems reuse the number of a deleted file.
            database.write_bytes(copy.read_bytes())
        else:
            copy.replace(database)

    def broken():
        if when != "before":
            assert live.state() == READY  # A live build serves the index it admitted,
            replace()
            assert live.state() == MISSING  # and no other file.
        if when == "during, and noticed":
            live.search("newest_marker")
            assert live.info().staleness_reason == "partial_index_failure"
        raise ValueError("synthetic parser fault")

    if when == "before":
        live.server.store_registry.close(live.repo_id)
        replace()
    result = _rebuild(live, monkeypatch, broken)
    assert result.action == "failed" and not result.previous_generation_serving
    _assert_refused(live)

    # Only a build brings the repository back.
    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"
    assert live.search("newest_marker") == {"newest.py"}


@pytest.mark.parametrize("replaced", [False, True])
def test_index_replaced_after_a_killed_build_is_refused(live, monkeypatch, replaced):
    database, copy = _build_twice(live)
    _kill_a_build(live, monkeypatch)
    assert live.state() == READY
    if replaced:
        live.server.store_registry.close(live.repo_id)
        copy.replace(database)
        _assert_refused(live)
    else:
        assert live.search("newest_marker") == {"newest.py"}


@pytest.mark.parametrize(
    "end", ["stopped", "stopped after a failure", "interrupted", "restore failed", "killed"]
)
def test_release_checks_the_index_file_once_more(live, monkeypatch, end):
    """The file can change between the last check and the registry's write."""
    database, copy = _build_twice(live)
    if end == "stopped after a failure":
        _rebuild(live, monkeypatch, _raising(ValueError("synthetic parser fault")))
    elif end == "killed":
        _kill_a_build(live, monkeypatch)
    release = live.server.registry.release_generation_mutation
    calls = []

    def replace_then_release(*args, **kwargs):
        live.server.store_registry.close(live.repo_id)
        copy.replace(database)
        calls.append(release(*args, **kwargs))
        return calls[-1]

    with monkeypatch.context() as patch:
        patch.setattr(live.server.registry, "release_generation_mutation", replace_then_release)
        if end == "killed":  # The next sync puts its index back, or builds a new one.
            result = live.manager.sync_repository_index(live.repo_id)
        elif end == "interrupted":
            with pytest.raises(KeyboardInterrupt):
                _rebuild(live, monkeypatch, _raising(KeyboardInterrupt()))
        elif end == "restore failed":
            result = live.manager._rebuild_repository_index_locked(
                live.repo_id, stage_operation=_unusable_archive, replace_derived=True
            )
        else:
            result = _rebuild(live, monkeypatch, _raising(RebuildShutdownRequested("synthetic")))
    assert calls == [True]
    if end != "killed":
        _assert_refused(live)
        if end != "interrupted":
            assert result.action == "failed" and not result.previous_generation_serving
        result = live.manager.sync_repository_index(live.repo_id)
    assert result.action == "full_index", result.error
    assert live.search("newest_marker") == {"newest.py"}


def _unusable_archive(_stage):
    raise ValueError("synthetic archive fault")


def test_replacement_that_a_search_noticed_is_not_forgotten(live, monkeypatch):
    _fail_a_rebuild(live, monkeypatch)
    database = Path(live.info().index_path)
    aside = database.with_name("aside.db")
    assert live.search("stable_3") == {"stable3.py"}
    copy = database.with_name("copy.db")
    copy.write_bytes(database.read_bytes())
    os.rename(database, aside)
    copy.replace(database)
    with pytest.raises(RuntimeError, match="replaced outside"):
        live.server.store_registry.get(live.repo_id)

    aside.replace(database)  # The admitted file again, but nobody knows what happened.
    assert live.state() == MISSING


@pytest.mark.parametrize("noticed", [False, True])
def test_index_replaced_before_a_build_is_refused_while_it_runs(live, monkeypatch, noticed):
    database, copy = _build_twice(live)
    if not noticed:
        live.server.store_registry.close(live.repo_id)
    copy.replace(database)
    if noticed:
        live.search("newest_marker")
        _assert_refused(live)
    seen = []  # A failed assertion inside the build would only fail the build.

    def look():
        answer = live.search("newest_marker")
        seen.append((live.state(), answer["code"] if isinstance(answer, dict) else "answered"))

    def look_and_fail():
        look()
        raise ValueError("synthetic parser fault")

    assert _rebuild(live, monkeypatch, look_and_fail).action == "failed"
    _assert_refused(live)
    # A build that succeeds settles it.
    assert _rebuild(live, monkeypatch, look).action == "full_index"
    assert seen == [(MISSING, "index_unavailable")] * 2
    assert live.search("newest_marker") == {"newest.py"}


def test_a_running_build_changes_nothing_for_a_healthy_or_a_missing_index(live, monkeypatch):
    seen = []

    def look():
        readiness = ReadinessClassifier.classify_registered(live.info())
        seen.append((readiness.state, bool(readiness.rebuild)))
        if readiness.ready:
            seen.append(live.search("stable_3"))

    assert _rebuild(live, monkeypatch, look).action == "full_index"
    assert _rebuild(live, monkeypatch, look).action == "full_index"
    first = (RepositoryReadinessState.MISSING_INDEX, True)
    assert seen == [first, (READY, True), {"stable3.py"}]


@pytest.mark.parametrize(
    "situation",
    ["first build", "after a failed first build", "after a replaced index", "new commit"],
)
def test_status_shows_the_running_build_and_advises_waiting(live, monkeypatch, situation):
    if situation != "after a replaced index":
        live.commit("part/inner.py", "inner_marker = 1\n")
    if situation == "after a failed first build":
        with monkeypatch.context() as patch:
            _break_the_parser(patch)
            assert live.manager.sync_repository_index(live.repo_id).action == "failed"
    if situation == "after a replaced index":
        _start_from(live, "replaced")
        before = build_health_row(live.info())
        assert before["rebuild"] is None and "Run reindex" in before["remediation"]
    elif situation == "new commit":
        _build(live)
        live.commit("newest.py", "newest_marker = 1\n")
    monkeypatch.chdir(live.repo)
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(live.server.registry.registry_path))
    seen = []

    def look():
        seen.append((build_health_row(live.info()), live.search("stable_3")))
        checks = run_preflight().checks
        seen.append([c.command for c in checks if "Registered repository" in c.message])
        seen.append(_hint(live))

    assert _rebuild(live, monkeypatch, look).action == "full_index"
    (row, answer), commands, hint = seen
    assert row["rebuild"]["in_progress"] and row["rebuild"]["target_commit"]
    for advice in (row["remediation"], row["rollout_remediation"], hint, *commands):
        assert "Wait for it to finish" in advice and "reindex" not in advice
    assert commands
    if situation == "new commit":
        assert row["query_status"] == "serving_stale"
    else:
        assert row["query_status"] == answer["code"] == "index_unavailable"
    assert build_health_row(live.info())["rebuild"] is None
    assert live.state() == READY


def test_edited_files_are_not_answered_with_a_sync(live):
    """A sync refuses them too, so the texts say what to do with the edits."""
    _start_from(live, "ready")
    (live.repo / "stable3.py").write_text("edited = 1\n")
    row = _status_row(live)
    assert row["readiness"] == row["rollout_status"] == "stale_commit"
    for advice in (row["remediation"], row["rollout_remediation"]):
        assert advice == "Commit or discard tracked edits before querying the committed index."
    # No build is needed here, so it does not matter whether builds are turned off.
    config = live.repo / ".mcp-index.json"
    config.write_text('{"enabled": false}')
    assert _status_row(live)["remediation"] == advice
    config.unlink()

    # Behind HEAD as well: first the edits, then the sync.
    live.commit("newest.py", "newest_marker = 1\n")
    row = _status_row(live)
    assert row["readiness"] == row["rollout_status"] == "stale_commit"
    for advice in (row["remediation"], row["rollout_remediation"]):
        assert advice.startswith("Commit or discard tracked edits first. Run `mcp-index repository")
    assert _hint(live) == row["remediation"]


def test_outdated_index_is_answered_with_a_sync(live):
    _start_from(live, "outdated")
    row = _status_row(live)
    for advice in (row["remediation"], row["rollout_remediation"]):
        assert "Run `mcp-index repository sync`" in advice
        assert "fix the cause and run it again." in advice and "reindex" not in advice
    assert live.manager.sync_repository_index(live.repo_id).action == "incremental_update"
    assert live.state() == READY


@pytest.mark.parametrize("ended", ["failed", "was cancelled"])
def test_kept_index_is_not_answered_with_a_sync_while_indexing_is_off(live, monkeypatch, ended):
    _fail_a_rebuild(live, monkeypatch)
    if ended == "was cancelled":
        live.server.registry.update_last_sync_error(live.repo_id, UPDATE_CANCELLED)
    config = live.repo / ".mcp-index.json"
    config.write_text('{"enabled": false}')
    assert live.manager.sync_repository_index(live.repo_id).code == "indexing_disabled"
    monkeypatch.chdir(live.repo)
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(live.server.registry.registry_path))
    (live.repo / ".mcp-index" / "artifact-metadata.json").write_text('{"commit": "older"}')
    checks = run_preflight().checks
    [preflight] = [c.message for c in checks if "last build" in c.message]
    [artifact] = [c.command for c in checks if "Restored artifact commit differs" in c.message]
    assert artifact.startswith("Indexing is disabled")
    row = _status_row(live)
    assert row["ready"] is True
    for advice in (row["rollout_remediation"], preflight):
        assert f"The last build {ended}" in advice
        before, _, after = advice.partition("Set it to true")
        assert "sync" in after and "sync" not in before

    config.unlink()
    assert "disabled" not in _status_row(live)["rollout_remediation"]
    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"


def _refuse_an_update(live, monkeypatch):
    """Commit a file, and refuse the update: a plugin cannot parse more files than allowed."""
    live.commit("newest.py", "newest_marker = 1\n")
    with monkeypatch.context() as patch:
        _break_the_parser(patch, error=ValueError)
        assert live.manager.sync_repository_index(live.repo_id, force_full=True).action == "failed"
    assert "python_plugin could not parse" in live.info().last_sync_error


def _assert_order(advice, *parts):
    places = [advice.find(part) for part in parts]
    assert -1 not in places and places == sorted(places), advice


FILES_FIRST = "Change these files or exclude them"


def test_refused_files_come_before_edits_and_the_sync(live, monkeypatch):
    _start_from(live, "ready")
    _refuse_an_update(live, monkeypatch)
    row = _status_row(live)
    assert row["readiness"] == "stale_commit"
    for advice in (row["remediation"], row["rollout_remediation"], _hint(live)):
        _assert_order(advice, FILES_FIRST, "repository sync`")

    (live.repo / "stable3.py").write_text("edited = 1\n")
    row = _status_row(live)
    for advice in (row["remediation"], row["rollout_remediation"], _hint(live)):
        _assert_order(advice, FILES_FIRST, "Commit or discard tracked edits", "repository sync`")
    git(live.repo, "checkout", "--", "stable3.py")

    # On another branch no build starts at all, so that comes first.
    git(live.repo, "switch", "-qc", "other")
    _assert_order(_status_row(live)["remediation"], "Switch to the tracked branch", FILES_FIRST)


@pytest.mark.parametrize("first_build", [True, False])
def test_refused_files_come_first_also_after_a_killed_retry(live, monkeypatch, first_build):
    if not first_build:
        _build(live)
    live.commit("part/inner.py", "inner_marker = 1\n")
    _refuse_an_update(live, monkeypatch)
    _kill_a_build(live, monkeypatch)
    row = _status_row(live)
    assert row["readiness"] == ("missing_index" if first_build else "stale_commit")
    for advice in (row["remediation"], row["rollout_remediation"], _hint(live)):
        _assert_order(advice, FILES_FIRST, "repository sync`")

    assert live.manager.sync_repository_index(live.repo_id).error is None
    assert live.state() == READY and live.info().last_sync_error is None


def test_full_rebuild_hint_names_what_restores_the_index(live):
    _start_from(live, "outdated")
    hint = _hint(live)
    assert "without `path`" in hint and "`mcp-index repository sync`" in hint
    assert "error" not in _reindex(live, "repository")
    assert live.state() == READY


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize(
    "obstacle, state, advice",
    [
        ("edits", "missing_index", "Commit or discard tracked edits first. Run reindex"),
        ("turned off", "missing_index", 'Indexing is disabled by "enabled": false'),
        ("other branch", "wrong_branch", "Switch to the tracked branch"),
    ],
)
def test_advice_names_what_keeps_a_sync_from_running(
    live, monkeypatch, failed, obstacle, state, advice
):
    live.commit("part/inner.py", "inner_marker = 1\n")
    if failed:
        _fail_a_rebuild(live, monkeypatch)
    else:
        _build(live)
    if obstacle == "other branch":
        git(live.repo, "switch", "-qc", "other")
    else:
        Path(live.info().index_path).unlink()
    if obstacle == "edits":
        (live.repo / "stable3.py").write_text("edited = 1\n")
    if obstacle == "turned off":
        (live.repo / ".mcp-index.json").write_text('{"enabled": false}')
    assert live.manager.sync_repository_index(live.repo_id).action in {"refused", "wrong_branch"}

    row = _status_row(live)
    assert row["readiness"] == state
    assert row["remediation"].startswith(advice)
    assert row["rollout_remediation"] == (
        f"The last build failed. {row['remediation']}" if failed else row["remediation"]
    )
    if state == "missing_index":
        assert _hint(live) == row["remediation"]


@pytest.mark.parametrize("behind", [False, True])
def test_edited_files_come_first_also_after_a_failure(live, monkeypatch, behind):
    _fail_a_rebuild(live, monkeypatch)
    if behind:
        live.commit("newest.py", "newest_marker = 1\n")
    (live.repo / "stable3.py").write_text("edited = 1\n")
    row = _status_row(live)
    assert (row["readiness"], row["rollout_status"]) == ("stale_commit", "partial_index_failure")
    advice = row["rollout_remediation"]
    assert "The last build failed" in advice and "Commit or discard tracked edits" in advice
    assert "Run a full reindex" not in advice
    assert ("first. Run `mcp-index repository sync`" in advice) is behind


@pytest.mark.parametrize("behind", [False, True])
def test_preflight_mentions_a_failure_that_kept_the_index(live, monkeypatch, behind):
    _fail_a_rebuild(live, monkeypatch)
    if behind:
        live.commit("newest.py", "newest_marker = 1\n")
    monkeypatch.chdir(live.repo)
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(live.server.registry.registry_path))
    result = run_preflight()
    assert result.status == "warning"
    texts = [f"{check.message} {check.command}" for check in result.checks]
    assert not any("--force-full" in text for text in texts)
    if behind:
        [text] = [text for text in texts if "readiness is stale_commit" in text]
        assert "Run `mcp-index repository sync` to update" in text
    else:
        [text] = [text for text in texts if "The last build failed" in text]
        assert "previous index stays in service" in text


def test_index_file_has_to_name_its_generation(live):
    info = _build(live)
    database = Path(info.index_path)
    inode = database.stat().st_ino
    assert owner_records.index_identity(database, info.index_generation) == inode
    assert owner_records.index_identity(database, "another") is None
    # An export leaves the generation out. So does an index from before staged
    # builds, but that one is not stored under a generation's name.
    export = database.with_name("export.db")
    with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(export)) as to:
        source.backup(to)
        to.execute("DELETE FROM index_config WHERE config_key = 'index_generation'")
        to.commit()
    assert owner_records.index_identity(export, "legacy") == export.stat().st_ino
    live.server.store_registry.close(live.repo_id)
    export.replace(database)
    assert owner_records.index_identity(database, info.index_generation) is None


@pytest.mark.parametrize("replaced", [False, True])
def test_record_of_an_earlier_version_vouches_only_for_its_generation(live, monkeypatch, replaced):
    database, copy = _build_twice(live)
    _kill_a_build(live, monkeypatch)
    path = live.repo / ".mcp-index" / "rebuild-owner.json"
    record = json.loads(path.read_text())
    for key in ("semantic_commit", "published_intact", "index_file", "after_failure"):
        del record[key]
    path.write_text(json.dumps({**record, "semantic": True}))
    assert live.state() == READY
    if replaced:
        copy.replace(database)
        assert live.state() == MISSING


@pytest.mark.parametrize("end", ["killed", "stopped", "interrupted"])
def test_failure_stays_on_record_when_the_next_build_does_not_finish(live, monkeypatch, end):
    _fail_a_rebuild(live, monkeypatch)
    if end == "killed":
        _kill_a_build(live, monkeypatch)
    elif end == "stopped":
        _rebuild(live, monkeypatch, _raising(RebuildShutdownRequested("synthetic")))
    else:
        with pytest.raises(KeyboardInterrupt):
            _rebuild(live, monkeypatch, _raising(KeyboardInterrupt()))
    assert live.search("stable_3") == {"stable3.py"}
    rows = live.server.call_tool("get_status", {})["repositories"]
    row = next(row for row in rows if row["repo_id"] == live.repo_id)
    assert (row["ready"], row["staleness_reason"]) == (True, "partial_index_failure")
    assert "stable3.py" in live.info().last_sync_error

    assert live.manager.sync_repository_index(live.repo_id).action == "full_index"
    assert live.info().staleness_reason is None
    assert not (live.repo / ".mcp-index" / "rebuild-owner.json").exists()


def _read_while_a_build_ends(live, patch, error, hook, read):
    """Return ``read()``, with a build that ends as soon as the reader calls ``hook``.

    ``hook`` is a module and the name of a function that the reader calls after
    it has taken the registry entry.
    """
    module, name = hook
    original = getattr(module, name)
    waiting, finish = threading.Event(), threading.Event()
    results = []

    def step():
        waiting.set()
        assert finish.wait(60)
        if error is not None:
            raise error

    builder = threading.Thread(target=lambda: results.append(_rebuild(live, patch, step)))
    builder.start()
    assert waiting.wait(60)

    def end_the_build_first(*args, **kwargs):
        if threading.current_thread() is not builder:
            finish.set()
            builder.join(60)
        return original(*args, **kwargs)

    try:
        with patch.context() as once:
            once.setattr(module, name, end_the_build_first)
            value = read()
    finally:
        finish.set()
        builder.join(60)
    assert not builder.is_alive() and len(results) == 1
    return value, results[0]


@pytest.mark.parametrize("surface", ["query", "status"])
@pytest.mark.parametrize("end", ["published", "stopped", "stopped after a failure", "failed"])
def test_reader_does_not_refuse_an_index_whose_build_just_ended(live, monkeypatch, end, surface):
    """The build ends after the reader took the registry entry, before it reads the record."""
    _build(live)
    if end == "stopped after a failure":
        _rebuild(live, monkeypatch, _raising(ValueError("synthetic parser fault")))
    resolver = live.server.repo_resolver
    error = {"published": None, "failed": ValueError("synthetic parser fault")}.get(
        end, RebuildShutdownRequested("synthetic")
    )

    def read():
        if surface == "query":
            return resolver.classify(live.repo).state.value
        (row,) = _build_repositories(resolver)
        assert row["last_indexed_commit"] == live.info().last_indexed_commit
        return row["readiness"]

    state, result = _read_while_a_build_ends(
        live, monkeypatch, error, (readiness_module, "_observe_git_state"), read
    )
    assert result.action == ("full_index" if end == "published" else "failed")
    assert state == "ready"


@pytest.mark.parametrize("end", ["published", "stopped"])
def test_open_store_is_checked_against_the_entry_after_the_build(live, monkeypatch, end):
    _build(live)
    stores = live.server.store_registry
    store = stores.get(live.repo_id)
    current, _result = _read_while_a_build_ends(
        live,
        monkeypatch,
        None if end == "published" else RebuildShutdownRequested("synthetic"),
        (importlib.import_module(type(stores).__module__), "serving_rebuild_owner"),
        lambda: stores.is_current(live.repo_id, store),
    )
    # A published build made the store obsolete; a stopped one did not.
    assert current is (end == "stopped")


def test_request_that_began_before_the_commit_is_served_during_its_build(live, monkeypatch):
    """One request reuses its git reading, which can be older than the running build."""
    _build(live)
    request = readiness_snapshot_context()
    classify = live.server.repo_resolver.classify
    assert request.run(classify, live.repo).ready
    live.commit("newest.py", "newest_marker = 1\n")
    seen = []
    _rebuild(live, monkeypatch, lambda: seen.append(request.run(classify, live.repo)))
    assert [(each.state, each.queryable) for each in seen] == [(STALE, True)]


def test_index_after_a_failure_serves_until_the_next_build_is_marked(live, monkeypatch):
    """A build writes its record first, and only then marks the registry entry."""
    _build(live)
    _rebuild(live, monkeypatch, _raising(ValueError("synthetic parser fault")))
    registry = live.server.registry
    begin = registry.begin_generation_mutation
    seen = []

    def read_then_begin(*args, **kwargs):
        assert live.info().staleness_reason == "partial_index_failure"
        seen.append((live.state(), live.search("stable_3")))
        return begin(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(registry, "begin_generation_mutation", read_then_begin)
        _rebuild(live, monkeypatch, lambda: None)
    assert seen == [(READY, {"stable3.py"})]


def test_readiness_looks_again_only_before_a_refusal_and_only_once(live, monkeypatch):
    _build(live)
    observe = readiness_module._observe_git_state
    calls = []

    def counted(path):
        calls.append(path)
        return observe(path)

    monkeypatch.setattr(readiness_module, "_observe_git_state", counted)
    classify = live.server.repo_resolver.classify
    assert classify(live.repo).ready and len(calls) == 1

    _kill_a_build(live, monkeypatch)
    (live.repo / ".mcp-index" / "rebuild-owner.json").unlink()
    calls.clear()
    assert classify(live.repo).state == MISSING and len(calls) == 2


@pytest.mark.parametrize("scope", ["repository", "file", "folder"])
def test_the_python_client_refuses_a_reindex_it_cannot_do(live, monkeypatch, scope):
    live.commit("part/inner.py", "inner_marker = 1\n")
    before = _build(live)
    target = {"file": live.repo / "stable3.py", "folder": live.repo / "part"}.get(scope)
    monkeypatch.setenv("MCP_USE_SIMPLE_DISPATCHER", "true")
    registry_path = live.server.registry.registry_path
    with IndexItClient(workspace_root=live.repo, registry_path=registry_path) as client:
        result = client.reindex(path=target)
        assert (result.mode, result.mutation_performed) == (None, False)
        assert result.path == str(target or live.repo)
        assert "MCP_USE_SIMPLE_DISPATCHER" in result.message
        assert "mcp-index repository sync" in result.message
        assert client.search_code(ClientSearchOptions(query="stable_3")).results
    assert live.info().staleness_reason is None
    assert live.info().index_generation == before.index_generation
    assert live.state() == READY


def _assert_fits_the_reindex_schema(answer):
    # Clients check structured answers against it, refusals included.
    [tool] = [tool for tool in _build_tool_list() if tool.name == "reindex"]
    jsonschema.validate(answer, tool.output_schema)


@pytest.mark.parametrize("scope", ["repository", "file", "folder", "outdated"])
def test_reindex_without_a_dispatcher_that_can_index_changes_nothing(live, scope):
    """MCP_USE_SIMPLE_DISPATCHER=true: the server only reads."""
    live.commit("part/inner.py", "inner_marker = 1\n")
    before = _build(live)
    if scope == "outdated":
        live.commit("later.py", "later_marker = 1\n")
    target = {"file": live.repo / "stable3.py", "folder": live.repo / "part"}.get(scope, live.repo)
    simple = SimpleDispatcher()
    server = live.server
    record = live.repo / ".mcp-index" / "rebuild-owner.json"
    owner_before = record.read_bytes() if record.exists() else None

    [answer] = asyncio.run(
        handle_reindex(
            arguments={"path": str(target)},
            dispatcher=simple,
            repo_resolver=server.repo_resolver,
            git_index_manager=GitAwareIndexManager(
                server.registry, simple, server.repo_resolver, server.store_registry
            ),
        )
    )

    refusal = json.loads(answer.text)
    _assert_fits_the_reindex_schema(refusal)
    assert refusal["code"] == "reindex_unsupported"
    assert refusal["mutation_performed"] is False
    assert "MCP_USE_SIMPLE_DISPATCHER" in refusal["message"]
    assert "mcp-index repository sync" in refusal["message"]
    assert live.info().staleness_reason is None
    assert live.info().index_generation == before.index_generation
    assert (record.read_bytes() if record.exists() else None) == owner_before
    if scope == "outdated":
        assert live.state() == STALE
    else:
        assert live.state() == READY
        assert live.search("stable_3") == {"stable3.py"}


TASK = SimpleNamespace(is_task=True)


@pytest.mark.parametrize(
    "case, code",
    [
        ("folder outside the roots", "path_outside_allowed_roots"),
        ("repository outside the roots", "path_outside_allowed_roots"),
        ("outdated file outside the roots", "path_outside_allowed_roots"),
        ("two repositories", "conflicting_path_and_repository"),
        ("file of another folder", "path_outside_selected_repository"),
        ("missing file", None),
        ("missing file, outdated", None),
        ("unregistered", "unregistered_repository"),
        ("other branch", "wrong_branch"),
        ("outdated file", "full_rebuild_required"),
        ("repository as a task", "task_scope_unsupported"),
        ("outdated repository as a task", "task_scope_unsupported"),
        ("tracked edits", None),
        ("turned off", "indexing_disabled"),
        ("file that fails", "reindex_failed"),
        ("folder that fails", "reindex_failed"),
        ("repository that fails", "reindex_failed"),
    ],
)
def test_reindex_refusals_fit_the_schema_of_the_tool(live, monkeypatch, tmp_path, case, code):
    _build(live)
    repo = live.repo
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.py").write_text("x = 1\n")
    arguments, task = {"path": str(repo)}, None
    if "outdated" in case:
        live.commit("later.py", "later_marker = 1\n")
    if "fails" in case:
        live.commit("part/bad.py", "fine = 1\n")
        assert live.manager.sync_repository_index(live.repo_id).error is None

        def broken(*_args):
            raise RuntimeError("synthetic parser fault")

        monkeypatch.setattr(PythonPlugin, "indexFile", broken)
    roots = outside if "outside the roots" in case else tmp_path
    # boot_test_server restores this on exit. monkeypatch would undo it later and put
    # back the server's own value, for all tests that follow.
    os.environ["MCP_ALLOWED_ROOTS"] = str(roots)
    if case == "repository outside the roots":
        arguments = {"repository": str(repo)}
    elif case in {"outdated file outside the roots", "outdated file"}:
        arguments = {"path": str(repo / "stable3.py")}
    elif case == "two repositories":
        other, _ = build_temp_repo(tmp_path, "other", seed_files=SEED)
        live.server.registry.register_repository(str(other))
        arguments = {"path": str(repo), "repository": str(other)}
    elif case == "file of another folder":
        arguments = {"path": str(outside / "notes.py"), "repository": live.repo_id}
    elif case.startswith("missing file"):
        arguments = {"path": str(repo / "nowhere.py")}
    elif case == "unregistered":
        arguments = {"path": str(outside)}
    elif case == "other branch":
        git(repo, "checkout", "-q", "-b", "side")
    elif case == "tracked edits":
        (repo / "stable3.py").write_text("edited = 1\n")
    elif case == "turned off":
        (repo / ".mcp-index.json").write_text('{"enabled": false}')
    elif case == "file that fails":
        arguments = {"path": str(repo / "part" / "bad.py")}
    elif case == "folder that fails":
        arguments = {"path": str(repo / "part")}
    if "as a task" in case:
        task = TASK

    [answer] = asyncio.run(
        handle_reindex(
            arguments=arguments,
            dispatcher=live.server.dispatcher,
            repo_resolver=live.server.repo_resolver,
            git_index_manager=live.manager,
            request_experimental=task,
        )
    )

    refusal = json.loads(answer.text)
    _assert_fits_the_reindex_schema(refusal)
    assert refusal.get("code") == code or code is None
    assert "indexed_files" not in refusal
