"""``{"enabled": false}`` in ``.mcp-index.json`` stops indexing and keeps an existing index."""

import json
import logging
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import jsonschema
import pytest
from watchdog.events import FileModifiedEvent

from mcp_server import gateway
from mcp_server.artifacts.multi_repo_artifact_coordinator import MultiRepoArtifactCoordinator
from mcp_server.cli import repository_commands
from mcp_server.cli.artifact_commands import artifact
from mcp_server.cli.history_commands import history
from mcp_server.cli.repository_commands import repository
from mcp_server.cli.stdio_runner import _build_tool_list
from mcp_server.cli.tool_handlers import handle_reindex
from mcp_server.client import open_client
from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.indexing.lock_registry import lock_registry
from mcp_server.storage.git_index_manager import GitAwareIndexManager, IndexSyncResult
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.store_registry import StoreRegistry
from mcp_server.utils.grammar_cache import CACHE_DIR_ENV, resolve_cache_root
from mcp_server.watcher.file_watcher import _Handler
from mcp_server.watcher.ref_poller import RefPoller
from mcp_server.watcher_multi_repo import MultiRepositoryHandler, MultiRepositoryWatcher
from tests.test_issue_145_rebuild_decisions import _commit_all
from tests.test_v13_data_storage import runtime  # noqa: F401

HOOKS = Path(__file__).parent.parent / "mcp-index-kit" / "hooks"
DISABLED = '{"enabled": false}'
#: Files that must leave indexing on, exactly as before the setting was read.
NOT_DISABLED = {
    "true": '{"enabled": true}',
    "missing-key": '{"version": "1.0"}',
    "null": '{"enabled": null}',
    "nested-only": '{"semantic_search": {"enabled": false}, "github_artifacts": {"enabled": false}}',
    "malformed": '{"enabled": false',
    "not-an-object": "[false]",
    "empty": "",
}


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch, tmp_path):
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    # The default grammar cache is found through HOME.
    grammars = resolve_cache_root()
    if grammars is not None:
        monkeypatch.setenv(CACHE_DIR_ENV, str(grammars))
    monkeypatch.setenv("HOME", str(tmp_path))


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _configure(repo: Path, content: str) -> None:
    (repo / ".mcp-index.json").write_text(content)


@pytest.fixture
def registered(tmp_path) -> SimpleNamespace:
    """A registered repository without an index. conftest isolates the registry."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    (path / "README.md").write_text("disabled fixture\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "first")
    (path / ".git" / "info" / "exclude").write_text("/.mcp-index/\n/.mcp-index.json\n")
    registry = RepositoryRegistry()
    repo_id = registry.register_repository(str(path))
    return SimpleNamespace(path=path, id=repo_id, registry=registry)


def _run(command, capsys, *args: str) -> tuple[int, str]:
    # Not CliRunner: live logging (``-o log_cli=true``) resets sys.stdout and loses its output.
    capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        command.main([*args], prog_name="mcp-index")
    out, err = capsys.readouterr()
    return exited.value.code or 0, out + err


# --- the setting ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", [*NOT_DISABLED.values(), '{"enabled": "false"}', "\xff"])
def test_only_a_literal_top_level_false_disables(tmp_path, content):
    from mcp_server.config.index_config import indexing_disabled

    assert not indexing_disabled(tmp_path)
    (tmp_path / ".mcp-index.json").write_bytes(content.encode("latin-1"))
    assert not indexing_disabled(tmp_path)
    _configure(tmp_path, '{"version": "1.0", "enabled": false}')
    assert indexing_disabled(str(tmp_path))
    # A byte order mark, as some Windows editors write. jq skips it as well.
    (tmp_path / ".mcp-index.json").write_bytes(b"\xef\xbb\xbf" + DISABLED.encode())
    assert indexing_disabled(tmp_path)


def test_a_folder_or_pipe_in_place_of_the_file_is_ignored(tmp_path):
    from mcp_server.config.index_config import indexing_disabled

    (tmp_path / "folder" / ".mcp-index.json").mkdir(parents=True)
    assert not indexing_disabled(tmp_path / "folder")
    os.mkfifo(tmp_path / ".mcp-index.json")
    assert not indexing_disabled(tmp_path)


def test_automatic_work_says_so_once_until_enabled_again(tmp_path, caplog):
    from mcp_server.config.index_config import skip_disabled_repository

    with caplog.at_level(logging.WARNING, logger="mcp_server.config.index_config"):
        for content, skipped in [(DISABLED, True), ("{}", False), (DISABLED, True)]:
            _configure(tmp_path, content)
            for _ in range(3):
                assert skip_disabled_repository(tmp_path) is skipped
    messages = [r.getMessage() for r in caplog.records if "Skipping automatic" in r.getMessage()]
    assert len(messages) == 2
    assert str(tmp_path / ".mcp-index.json") in messages[0]
    assert '"enabled": false' in messages[0]


# --- the index manager ---------------------------------------------------------------------


def _state(repo: Path) -> dict[str, bytes]:
    """The registry and every index file. Any reader may create an empty -wal and -shm."""
    root = repo.parent
    files = [root / "registry.json", *(root / "indexes").rglob("*"), *(repo.rglob("*"))]
    return {
        str(path): path.read_bytes()
        for path in files
        if path.is_file()
        and ".git" not in path.relative_to(root).parts
        and not path.name.endswith(("-wal", "-shm", ".lock"))
    }


def test_disabled_repository_is_refused_unchanged_and_indexes_when_enabled(
    runtime, tmp_path  # noqa: F811
):
    repo, registry, repo_id, _, manager = runtime
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n/.mcp-index.json\n")
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    (repo / "hello.py").write_text("def after_disabling(): pass\n")
    head = _commit_all(repo, "a commit nobody asked to index")
    _configure(repo, DISABLED)

    extracted = tmp_path / "extracted"
    extracted.mkdir()
    with (
        closing(sqlite3.connect(registry.get(repo_id).index_path)) as source,
        closing(sqlite3.connect(extracted / "current.db")) as target,
    ):
        source.backup(target)

    before = _state(repo)
    results = [
        manager.sync_repository_index(repo_id),
        manager.sync_repository_index(repo_id, force_full=True, reason="operator"),
        manager.sync_repository_index(repo_id, require_auto_sync=True),
        manager.enqueue_full_rescan(repo_id, require_auto_sync=True),
        manager.repair_repository_drift(repo_id, modified=["hello.py"]),
        manager.rebuild_repository_index(repo_id),
        manager.restore_verified_artifact(repo_id, extracted, expected_commit=head),
        manager.sync_all_repositories(force_full=True)[repo_id],
    ]
    for result in results:
        assert (result.action, result.code) == ("refused", "indexing_disabled")
        assert str(repo / ".mcp-index.json") in result.error
        assert '"enabled": false' in result.error
    assert _state(repo) == before
    with closing(sqlite3.connect(registry.get(repo_id).index_path)) as kept:
        assert kept.execute("SELECT COUNT(*) FROM files").fetchone()[0] > 0

    _configure(repo, '{"enabled": true}')
    assert manager.sync_repository_index(repo_id).action in {"full_index", "incremental_update"}
    assert registry.get(repo_id).last_indexed_commit == head


@pytest.mark.parametrize("content", NOT_DISABLED.values(), ids=NOT_DISABLED)
def test_any_other_file_keeps_indexing(runtime, content):  # noqa: F811
    repo, registry, repo_id, _, manager = runtime
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n/.mcp-index.json\n")
    _configure(repo, content)
    assert manager.sync_repository_index(repo_id).action == "full_index"
    assert registry.get(repo_id).last_indexed_commit == _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("moment", ["before", "while waiting for the lock"])
def test_a_refusal_creates_nothing_in_the_repository(registered, tmp_path, monkeypatch, moment):
    manager = GitAwareIndexManager(registered.registry, MagicMock())
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    with closing(sqlite3.connect(extracted / "current.db")) as database:
        database.execute("CREATE TABLE config (key TEXT, value TEXT)")
        database.commit()
    waits = []

    @contextmanager
    def acquire(*_args, **_kwargs):
        waits.append(moment)
        _configure(registered.path, DISABLED)
        yield

    monkeypatch.setattr(lock_registry, "acquire", acquire)
    operations = [
        lambda: manager.sync_repository_index(registered.id),
        lambda: manager.sync_repository_index(registered.id, force_full=True),
        lambda: manager.repair_repository_drift(registered.id, modified=["README.md"]),
        lambda: manager.rebuild_repository_index(registered.id),
        lambda: manager.restore_verified_artifact(registered.id, extracted, expected_commit="0"),
    ]
    entry = registered.registry.registry_path.read_bytes()
    for operation in operations:
        _configure(registered.path, DISABLED if moment == "before" else "{}")
        result = operation()
        assert (result.action, result.code) == ("refused", "indexing_disabled")
    assert len(waits) == (0 if moment == "before" else len(operations))
    assert sorted(path.name for path in registered.path.iterdir()) == [
        ".git",
        ".mcp-index.json",
        "README.md",
    ]
    assert registered.registry.registry_path.read_bytes() == entry


def _resolver(manager) -> RepoResolver:
    resolver = RepoResolver(manager.registry, StoreRegistry.for_registry(manager.registry))
    resolver._index_manager = manager
    return resolver


@pytest.mark.parametrize("scope", ["repository", "file"])
async def test_mcp_reindex_names_the_setting(runtime, scope):  # noqa: F811
    repo, _registry, repo_id, _, manager = runtime
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n/.mcp-index.json\n")
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    _configure(repo, DISABLED)
    before = _state(repo)

    resolver = _resolver(manager)
    arguments = (
        {"repository": repo_id} if scope == "repository" else {"path": str(repo / "hello.py")}
    )
    result = await handle_reindex(
        arguments=arguments,
        dispatcher=manager.dispatcher,
        repo_resolver=resolver,
        git_index_manager=manager,
    )

    payload = json.loads(result[0].text)
    schema = next(tool.output_schema for tool in _build_tool_list() if tool.name == "reindex")
    jsonschema.validate(payload, schema)
    assert payload["code"] == "indexing_disabled"
    assert str(repo / ".mcp-index.json") in payload["message"]
    assert payload["mutation_performed"] is False
    assert _state(repo) == before


@pytest.mark.parametrize("scope", ["stale repository", "repository", "file"])
async def test_gateway_reindex_answers_409(runtime, monkeypatch, scope):  # noqa: F811
    repo, _registry, repo_id, _, manager = runtime
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n/.mcp-index.json\n")
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    if scope == "stale repository":
        (repo / "hello.py").write_text("def later(): pass\n")
        _commit_all(repo, "a commit that is not indexed")
    _configure(repo, DISABLED)
    resolver = _resolver(manager)
    monkeypatch.setattr(gateway, "dispatcher", manager.dispatcher)
    monkeypatch.setattr(gateway, "repo_resolver", resolver)
    monkeypatch.setattr(gateway, "git_index_manager", manager)
    monkeypatch.setattr(gateway, "get_repo_ctx", lambda _request: resolver.resolve(repo))
    before = _state(repo)

    request = SimpleNamespace(headers={}, query_params={"repository": repo_id})
    with pytest.raises(gateway.HTTPException) as error:
        await gateway.reindex(
            request, path="hello.py" if scope == "file" else None, current_user=None
        )

    assert error.value.status_code == 409
    assert error.value.detail["code"] == "indexing_disabled"
    assert str(repo / ".mcp-index.json") in error.value.detail["message"]
    assert _state(repo) == before


def test_python_client_returns_a_refusal(runtime):  # noqa: F811
    repo, registry, repo_id, _, manager = runtime
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n/.mcp-index.json\n")
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    _configure(repo, DISABLED)
    generation = registry.get(repo_id).index_generation
    with open_client(workspace_root=repo, registry_path=registry.registry_path) as client:
        for path in (None, "hello.py"):
            result = client.reindex(path=path)
            assert result.mutation_performed is False
            assert str(repo / ".mcp-index.json") in result.message
    assert registry.get(repo_id).index_generation == generation


# --- commands ------------------------------------------------------------------------------


def test_explicit_sync_refuses_and_names_the_file(registered, capsys, monkeypatch):
    monkeypatch.setattr(repository_commands, "EnhancedDispatcher", MagicMock())
    _configure(registered.path, DISABLED)
    for extra in ([], ["--force-full"]):
        code, output = _run(repository, capsys, "sync", "--repo-id", registered.id, *extra)
        assert code == 1, output
        assert "Sync refused" in output
        assert str(registered.path / ".mcp-index.json") in output
        assert '"enabled": false' in output
    assert not (registered.path / ".mcp-index").exists()


def test_sync_all_skips_it_and_succeeds(registered, capsys, monkeypatch):
    monkeypatch.setattr(repository_commands, "EnhancedDispatcher", MagicMock())
    _configure(registered.path, DISABLED)
    code, output = _run(repository, capsys, "sync", "--all")
    assert code == 0, output
    assert output.count("Skipped repo: Indexing is disabled") == 1
    assert "No active auto-sync repositories" not in output
    assert not (registered.path / ".mcp-index").exists()


def test_status_and_list_show_it(registered, capsys):
    line = 'Indexing: disabled by "enabled": false in .mcp-index.json'
    commands = (["status", "--repo-id", registered.id], ["list"], ["list", "--verbose"])
    for content, shown in [(DISABLED, True), *((text, False) for text in NOT_DISABLED.values())]:
        _configure(registered.path, content)
        for command in commands:
            code, output = _run(repository, capsys, *command)
            assert code == 0, output
            assert (line in output) is shown, (content, command)


@pytest.mark.parametrize(
    "content, problem",
    [
        (b'{\n  "enabled": false,\n  "note": s3cret\n}', "invalid JSON at line 3, column 11"),
        (b"", "invalid JSON at line 1, column 1"),
        (b"\xff", "it is not UTF-8 text"),
        (b"[false]", "it is not a JSON object"),
        (b"[" * 200_000, "its JSON is too large or nested too deeply"),
        ("folder", "it is not a regular file"),
        (b'{"enabled": true}', None),
        (None, None),
    ],
    ids=["syntax", "empty", "encoding", "array", "nesting", "folder", "usable", "missing"],
)
def test_status_says_when_the_file_is_ignored(registered, capsys, content, problem):
    config = registered.path / ".mcp-index.json"
    if content == "folder":
        config.mkdir()
    elif content is not None:
        config.write_bytes(content)
    code, output = _run(repository, capsys, "status", "--repo-id", registered.id)
    assert code == 0, output
    if problem:
        line = f"Indexing: on; .mcp-index.json is ignored because of a problem: {problem}\n"
        assert line in output
    else:
        assert "Indexing: " not in output
    assert "s3cret" not in output


def test_workspace_commands_skip_it_without_failing(registered, monkeypatch):
    for name in ("IndexArtifactDownloader", "IndexArtifactUploader"):
        monkeypatch.setattr(
            f"mcp_server.artifacts.multi_repo_artifact_coordinator.{name}",
            Mock(side_effect=AssertionError("a disabled repository reached artifacts")),
        )
    _configure(registered.path, DISABLED)
    coordinator = MultiRepoArtifactCoordinator()
    before = coordinator.multi_repo_manager.registry.get(registered.id)

    for operation in ("publish", "fetch", "reconcile"):
        (result,) = getattr(coordinator, f"{operation}_workspace")([registered.id])
        assert (result.action, result.success) == (operation, True)
        assert str(registered.path / ".mcp-index.json") in result.details["skipped"]
    after = coordinator.multi_repo_manager.registry.get(registered.id)
    assert after.artifact_health == before.artifact_health
    (status,) = coordinator.get_workspace_status([registered.id])
    assert "Indexing is disabled" in status.details["indexing"]


@pytest.mark.parametrize(
    "command", [["pull", "--latest"], ["recover", "--branch", "main"], ["sync"]]
)
def test_artifact_restore_is_refused_before_any_download(registered, capsys, monkeypatch, command):
    downloader = Mock(side_effect=AssertionError("download started"))
    monkeypatch.setattr("mcp_server.cli.artifact_commands.IndexArtifactDownloader", downloader)
    _configure(registered.path, DISABLED)
    code, output = _run(artifact, capsys, *command, "--repository", registered.id)
    assert code == 1
    assert str(registered.path / ".mcp-index.json") in output
    downloader.assert_not_called()


def test_history_ingest_is_refused_before_the_fetch(registered, capsys, monkeypatch):
    fetch = Mock(side_effect=AssertionError("GitHub was asked"))
    monkeypatch.setattr("mcp_server.cli.history_commands.fetch_github_issues", fetch)
    monkeypatch.chdir(registered.path)
    _configure(registered.path, DISABLED)
    code, output = _run(history, capsys, "ingest", "--repo", "owner/repo")
    assert code == 1
    assert str(registered.path / ".mcp-index.json") in output
    fetch.assert_not_called()


# --- automatic work ------------------------------------------------------------------------


def test_ref_poller_leaves_it_alone_until_enabled(registered, caplog):
    info = registered.registry.get(registered.id)
    manager = MagicMock()
    poller = RefPoller(MagicMock(), manager, MagicMock(), MagicMock())
    _configure(registered.path, DISABLED)
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            poller._poll_one(info)
    assert manager.mock_calls == []
    assert len([r for r in caplog.records if "Indexing is disabled" in r.getMessage()]) == 1

    _configure(registered.path, "{}")
    poller._poll_one(info)
    manager.sync_repository_index.assert_called_once()


def test_file_watcher_leaves_it_alone_until_enabled(runtime, monkeypatch):  # noqa: F811
    repo, _registry, repo_id, _, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    handler = _Handler(manager.dispatcher, ctx=manager._resolve_ctx(repo_id), index_manager=manager)
    handler.stop()  # the background worker; the calls below are direct
    sync = Mock(return_value=IndexSyncResult(action="up_to_date", commit=""))
    monkeypatch.setattr(manager, "sync_repository_index", sync)
    _configure(repo, DISABLED)
    handler._retry_later()
    assert handler._reconcile_if_managed(repo / "hello.py")
    sync.assert_not_called()
    assert handler._retry_at is None

    _configure(repo, "{}")
    assert handler._reconcile_if_managed(repo / "hello.py")
    sync.assert_called_once()


def _watcher(registry, manager) -> MultiRepositoryWatcher:
    return MultiRepositoryWatcher(
        registry,
        MagicMock(),
        manager,
        artifact_manager=MagicMock(),
        repo_resolver=Mock(spec=RepoResolver),
    )


def test_watcher_leaves_it_alone_until_enabled(registered):
    manager = MagicMock()
    manager.shutdown_requested.return_value = False
    watcher = _watcher(registered.registry, manager)
    watcher.request_rescan = Mock()
    watcher.executor.shutdown()
    watcher.executor = Mock()
    info = registered.registry.get(registered.id)
    context = SimpleNamespace(repo_id=registered.id, registry_entry=info, tracked_branch="main")
    watcher.repo_resolver.resolve.return_value = context
    handler = MultiRepositoryHandler(registered.id, registered.path, watcher, ctx=context)
    watcher.watchers[registered.id] = handler
    watcher.running = True
    event = FileModifiedEvent(str(registered.path / "README.md"))
    roots = watcher.sweeper._repo_roots_provider

    _configure(registered.path, DISABLED)
    handler.on_any_event(event)
    watcher.on_git_commit(registered.id, "0" * 40)
    watcher.sync_all_repositories()
    assert roots() == {}
    watcher._generation_state = Mock(return_value="broken")
    assert watcher._recover_failed_generation(registered.id) is True
    manager.sync_repository_index.assert_not_called()
    manager.repair_repository_drift.assert_not_called()
    watcher.executor.submit.assert_not_called()
    watcher.request_rescan.assert_not_called()

    _configure(registered.path, '{"enabled": true}')
    handler.on_any_event(event)
    watcher.on_git_commit(registered.id, "0" * 40)
    assert [*roots()] == [registered.id]
    manager.sync_repository_index.assert_called_once()
    watcher.executor.submit.assert_called_once()


# --- shell hooks ---------------------------------------------------------------------------

UPLOAD = "artifact push --skip-if-current"
#: hook -> (arguments, the call it makes when it runs, its other setting as JSON when false)
HOOK_CASES = {
    "post-commit": (
        [],
        "repository sync",
        ['{"repository_tracking": {"auto_sync_on_commit": false}}'],
    ),
    "pre-push": (
        [],
        UPLOAD,
        ['{"auto_upload": false}', '{"artifact_sync": {"auto_upload": false}}'],
    ),
    "post-merge": ([], "download", ['{"auto_download": false}']),
    "post-checkout": (["old", "new", "1"], None, ['{"auto_download": false}']),
    "post-clone": (
        [],
        "register",
        ['{"auto_download": false}', '{"artifact_sync": {"auto_download": false}}'],
    ),
}


@pytest.fixture
def run_hook(registered, tmp_path, monkeypatch):
    if shutil.which("jq") is None:
        (pytest.fail if os.environ.get("CI") else pytest.skip)("the hooks need jq")
    log = tmp_path / "calls.log"
    programs = tmp_path / "bin"
    programs.mkdir()
    for name in ("mcp-index", "gh"):
        program = programs / name
        program.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
        program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    download = registered.path / "mcp-index-kit" / "templates" / "download-index.sh"
    download.parent.mkdir(parents=True)
    download.write_text(f'echo download >> "{log}"\n')
    _git(registered.path, "commit", "-q", "--allow-empty", "-m", "second")

    def run(hook: str, content: str) -> tuple[str, str]:
        _configure(registered.path, content)
        log.write_text("")
        result = subprocess.run(
            ["bash", str(HOOKS / hook), *HOOK_CASES[hook][0]],
            cwd=registered.path,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout, log.read_text()

    return run


@pytest.mark.parametrize("hook", HOOK_CASES)
def test_hook_respects_settings_that_are_false(run_hook, hook):
    _arguments, _call, others = HOOK_CASES[hook]
    output, calls = run_hook(hook, DISABLED)
    assert calls == ""
    assert output.splitlines() == [
        'MCP Index: skipped, disabled by "enabled": false in .mcp-index.json'
    ]
    for content in others:
        assert run_hook(hook, content) == ("", "")


@pytest.mark.parametrize("status", [0, 1])
def test_post_commit_reports_success_only_after_a_sync_that_worked(run_hook, tmp_path, status):
    program = tmp_path / "bin" / "mcp-index"
    program.write_text(f"#!/bin/sh\necho output of the sync\nexit {status}\n")
    output, _calls = run_hook("post-commit", "{}")  # run_hook asserts exit 0
    assert "output of the sync" in output
    assert ("Index updated for commit" in output) is (status == 0)


@pytest.mark.parametrize("hook", HOOK_CASES)
def test_hook_still_runs_with_any_other_file(run_hook, hook):
    _arguments, call, _others = HOOK_CASES[hook]
    # jq prints nothing for an empty file, which has always skipped the hooks.
    for content in [text for text in NOT_DISABLED.values() if text]:
        output, calls = run_hook(hook, content)
        assert "MCP Index" in output
        assert "skipped, disabled" not in output
        if call is not None:
            assert call in calls, content
