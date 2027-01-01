"""Regression checks for the December review's language ownership findings."""

from __future__ import annotations

import os
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.indexing.admission import UNSUPPORTED_EXTENSION, plugin_admission_reason
from mcp_server.plugins.c_plugin.plugin import Plugin as CPlugin
from mcp_server.plugins.cpp_plugin.plugin import Plugin as CppPlugin
from mcp_server.plugins.html_css_plugin.plugin import Plugin as HtmlCssPlugin
from mcp_server.plugins.js_plugin import plugin as js
from mcp_server.plugins.language_registry import (
    LANGUAGE_CONFIGS,
    get_all_extensions,
    get_language_by_extension,
)
from mcp_server.plugins.memory_aware_manager import (
    MemoryAwarePluginManager,
    PluginBackpressureError,
)
from mcp_server.plugins.plugin_set_registry import PluginSetRegistry
from mcp_server.plugins.python_plugin.plugin import Plugin as PythonPlugin
from mcp_server.plugins.python_plugin.plugin_semantic import PythonPluginSemantic
from mcp_server.plugins.sandboxed_plugin import SandboxedPlugin
from mcp_server.plugins.typescript_plugin import plugin as ts
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils import grammar_cache
from mcp_server.watcher.sweeper import WatcherSweeper

SOURCES = {
    "first.js": "export function first() { return 1; }\n",
    "view.tsx": "export const View = () => <div />;\n",
    "panel.jsx": "export function Panel() { return <p>visible</p>; }\n",
    "types.ts": "export interface Props { title: string; }\n",
    "main.py": "def main():\n    return 1\n",
    "app.pyw": "def launch():\n    return 2\n",
}


def _require_grammars(*names: str) -> None:
    missing = set(names) - set(grammar_cache.cached_grammars())
    if missing:
        message = f"Missing local grammars: {sorted(missing)}"
        if os.getenv("MCP_REQUIRE_GRAMMARS") == "1":
            pytest.fail(message)
        pytest.skip(message)


def _dispatcher(*plugins, advanced: bool = False) -> EnhancedDispatcher:
    return EnhancedDispatcher(
        plugins=list(plugins),
        enable_advanced_features=advanced,
        semantic_search_enabled=False,
        multi_repo_enabled=False,
        plugin_set_registry=PluginSetRegistry(MemoryAwarePluginManager(max_workers=2)),
    )


def test_registered_extensions_agree_with_admission_and_workers(tmp_path, monkeypatch) -> None:
    _require_grammars("javascript", "typescript", "tsx", "python")
    monkeypatch.chdir(tmp_path)
    for language, plugin in (
        ("javascript", js.Plugin()),
        ("typescript", ts.Plugin()),
        ("python", PythonPlugin()),
        ("python", PythonPluginSemantic()),
    ):
        for extension in LANGUAGE_CONFIGS[language]["extensions"]:
            path = tmp_path / f"sample{extension}"
            assert get_language_by_extension(extension) == language
            assert plugin_admission_reason(path, tmp_path) is None
            assert extension in get_all_extensions()
            assert plugin.supports(path)
    assert get_language_by_extension(".jsx") == "javascript"
    assert get_language_by_extension(".pyw") == "python"
    for suffix, owner in [(".JsX", "javascript"), (".TSX", "typescript")]:
        assert get_language_by_extension(suffix) == owner
        assert suffix in get_all_extensions()
        assert plugin_admission_reason(tmp_path / f"test{suffix}", tmp_path) is None


def test_shared_headers_and_html_css_use_registered_owners(tmp_path, monkeypatch) -> None:
    _require_grammars("c", "cpp", "html", "css")
    monkeypatch.chdir(tmp_path)
    c, cpp, web = CPlugin(), CppPlugin(), HtmlCssPlugin()
    dispatcher = _dispatcher(cpp, c, web)
    try:
        for language, plugin in [("c", c), ("cpp", cpp), ("html", web), ("css", web)]:
            for extension in LANGUAGE_CONFIGS[language]["extensions"]:
                path = tmp_path / f"sample{extension}"
                assert plugin.supports(path)
                assert dispatcher._match_plugin(path) is (c if extension == ".h" else plugin)
        shard = web.indexFile("sample.xhtml", '<div id="title">Hello</div>')
        assert any(symbol["symbol"] == "#title" for symbol in shard["symbols"])
        for language in ("html", "css"):
            assert set(grammar_cache.grammars_for_language(language)) == {"html", "css"}
    finally:
        dispatcher.shutdown()


def test_lazy_admission_does_not_load_workers_for_unregistered_suffixes(tmp_path) -> None:
    dispatcher = _dispatcher()
    try:
        for suffix in (".PY", ".PyW", ".pyc", ".unknown"):
            path = tmp_path / f"file{suffix}"
            path.write_text("pass\n")
            assert dispatcher.index_admission_reason("repo", path, tmp_path, lambda _: False) == (
                UNSUPPORTED_EXTENSION
            )
        assert dispatcher.plugins() == []
    finally:
        dispatcher.shutdown()


def test_javascript_does_not_require_typescript(monkeypatch) -> None:
    _require_grammars("javascript")
    load = js._get_ts_language

    def javascript_only(name: str):
        assert name == "javascript"
        return load(name)

    monkeypatch.setattr(js, "_get_ts_language", javascript_only)
    plugin = js.Plugin()
    assert grammar_cache.grammars_for_language("javascript") == ("javascript",)
    assert plugin.indexFile("panel.jsx", SOURCES["panel.jsx"])["symbols"][0]["symbol"] == "Panel"


def test_missing_tsx_cannot_silently_substitute_typescript(monkeypatch) -> None:
    _require_grammars("javascript", "typescript")
    load = ts._get_ts_language

    def without_tsx(name: str):
        if name == "tsx":
            raise RuntimeError("missing tsx")
        return load(name)

    monkeypatch.setattr(ts, "_get_ts_language", without_tsx)
    with pytest.raises(RuntimeError, match="missing tsx"):
        ts.Plugin()


@pytest.mark.parametrize("advanced", [False, True])
def test_injected_workers_use_the_owner_in_either_order(tmp_path, monkeypatch, advanced) -> None:
    _require_grammars("javascript", "typescript", "tsx")
    monkeypatch.chdir(tmp_path)
    javascript, typescript = js.Plugin(), ts.Plugin()
    for plugins in [(javascript, typescript), (typescript, javascript)]:
        dispatcher = _dispatcher(*plugins, advanced=advanced)
        try:
            for name, owner in [
                ("first.js", javascript),
                ("panel.jsx", javascript),
                ("types.ts", typescript),
                ("view.tsx", typescript),
            ]:
                path = tmp_path / name
                assert dispatcher._match_plugin(path) is owner
                assert dispatcher._ensure_plugin_for_file(path) is owner
                assert dispatcher.get_plugins_for_file(Mock(), path)[0][0] is owner
        finally:
            dispatcher.shutdown()

    for plugin in (javascript, typescript):
        for suffix, grammar in [(".Ts", "typescript"), (".TsX", "tsx")]:
            parser = plugin._get_parser(Path("view" + suffix))
            assert parser.language == ts._get_ts_language(grammar)
            if grammar == "tsx":
                assert not parser.parse(SOURCES["view.tsx"].encode()).root_node.has_error


def test_absent_or_declining_owner_never_uses_resident_worker(tmp_path) -> None:
    resident = Mock(lang="js")
    resident.supports.return_value = True
    manager = Mock()
    manager.loaded_plugins_for.return_value = [resident]
    registry = PluginSetRegistry(manager)
    ctx = SimpleNamespace(repo_id="repo")
    path = tmp_path / "view.tsx"
    manager.get_plugin.return_value = None
    assert registry.plugins_for_file(ctx, path) == []
    owner = Mock(lang="typescript")
    owner.supports.return_value = False
    manager.get_plugin.return_value = owner
    assert registry.plugins_for_file(ctx, path) == []
    assert registry.plugins_for_file(ctx, tmp_path / "file.unknown") == []
    manager.get_plugin.side_effect = PluginBackpressureError("worker_limit", Mock())
    with pytest.raises(PluginBackpressureError):
        registry.plugins_for_file(ctx, path)
    resident.supports.assert_not_called()


def test_javascript_never_takes_what_the_typescript_owner_declines(tmp_path, monkeypatch) -> None:
    _require_grammars("javascript", "typescript", "tsx")
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "view.tsx"
    path.write_text(SOURCES["view.tsx"])
    (tmp_path / "tsconfig.json").write_text('{"include":["*"], "exclude":["view.tsx"]}')
    owner = ts.Plugin()
    dispatcher = _dispatcher(js.Plugin(), owner, advanced=True)
    try:
        # What the compiler leaves out is still searched (#225).
        assert dispatcher._match_plugin(path) is owner
        monkeypatch.setattr(owner, "supports", lambda _path: False)
        assert dispatcher.get_plugins_for_file(Mock(), path) == []
        with pytest.raises(RuntimeError, match="No plugin"):
            dispatcher._match_plugin(path)
    finally:
        dispatcher.shutdown()


def test_sandbox_walk_in_both_orders_and_after_eviction(tmp_path, monkeypatch) -> None:
    _require_grammars("javascript", "typescript", "tsx", "python")
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "repo"
    root.mkdir()
    for name, content in SOURCES.items():
        (root / name).write_text(content, encoding="utf-8")
    indexed = []
    original_index = SandboxedPlugin.indexFile

    def record_worker(plugin: SandboxedPlugin, path: Path, content: str):
        indexed.append((path.name, plugin.language))
        return original_index(plugin, path, content)

    monkeypatch.setattr(SandboxedPlugin, "indexFile", record_worker)
    expected_workers = {
        "first.js": "js",
        "view.tsx": "typescript",
        "panel.jsx": "js",
        "types.ts": "typescript",
        "main.py": "python",
        "app.pyw": "python",
    }
    orders = [
        list(SOURCES),
        ["view.tsx", "first.js", "types.ts", "panel.jsx", "app.pyw", "main.py"],
    ]
    snapshots = []
    dispatcher = _dispatcher()
    try:
        for index, names in enumerate(orders):
            indexed.clear()
            store = SQLiteStore(str(tmp_path / f"index-{index}.db"))
            ctx = RepoContext("repo", store, root, "main", SimpleNamespace(path=root, name="repo"))
            try:
                with monkeypatch.context() as patch:
                    patch.setattr(os, "walk", lambda directory, **kw: [(directory, [], names)])
                    stats = dispatcher.index_directory(ctx, root)
                assert stats["failed_files"] == 0, stats.get("errors")
                assert stats["indexed_files"] == len(SOURCES)
                assert stats["by_language"] == {"javascript": 2, "typescript": 2, "python": 2}
                assert indexed == [(name, expected_workers[name]) for name in names]
                with store._get_connection() as conn:
                    rows = {
                        tuple(row)
                        for row in conn.execute(
                            "SELECT relative_path, language, s.name, s.line_start, s.line_end "
                            "FROM files f JOIN symbols s ON f.id = s.file_id"
                        )
                    }
                    assert (
                        conn.execute(
                            "SELECT content FROM fts_code WHERE fts_code MATCH 'visible'"
                        ).fetchone()[0]
                        == SOURCES["panel.jsx"]
                    )
                assert ("view.tsx", "typescript", "View", 1, 1) in rows
                assert ("app.pyw", "python", "launch", 1, 2) in rows
                assert {row[0] for row in rows} == set(SOURCES)
                assert WatcherSweeper(None, lambda: {"repo": root}, store).sweep_once() == []
                snapshots.append(rows)
            finally:
                dispatcher._plugin_set_registry.evict(ctx.repo_id)
                store.close()
        assert snapshots[0] == snapshots[1]
    finally:
        dispatcher.shutdown()


@pytest.mark.integration
def test_staged_grammar_recovery_and_incremental_jsx_pyw_edits(tmp_path, monkeypatch) -> None:
    """The published SQLite rows and sweeper agree across real Git changes."""
    _require_grammars("javascript", "typescript", "tsx", "python")
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            cwd=root,
            check=True,
            capture_output=True,
        )

    git("init", "-b", "main")
    (root / ".git/info/exclude").write_text("/.mcp-index/\n")
    for name in ("first.js", "view.tsx", "main.py"):
        (root / name).write_text(SOURCES[name])
    # Ensure the two-file edits stay below the rebuild threshold.
    for i in range(5):
        (root / f"util{i}.py").write_text(f"def util{i}(): pass\n")
    git("add", ".")
    git("commit", "-m", "mixed sources")

    available = set(grammar_cache.cached_grammars()) - {"typescript"}
    monkeypatch.setattr(grammar_cache, "cached_grammars", lambda: sorted(available))
    monkeypatch.setattr(grammar_cache, "_offline_grammars", None)
    registry = RepositoryRegistry(tmp_path / "registry.json")
    repo_id = registry.register_repository(str(root))
    registry.get(repo_id).index_path.parent.mkdir(parents=True, exist_ok=True)
    dispatcher = _dispatcher()
    manager = GitAwareIndexManager(registry, dispatcher)

    def snapshot() -> dict[str, str]:
        info = RepositoryRegistry(registry.registry_path).get(repo_id)
        with closing(SQLiteStore(str(info.index_path))) as store:
            assert WatcherSweeper(None, lambda: {repo_id: root}, store).sweep_once() == []
            with store._get_connection() as conn:
                return dict(
                    conn.execute(
                        "SELECT relative_path, s.name FROM files f JOIN symbols s ON f.id = s.file_id "
                        "WHERE f.is_deleted = FALSE"
                    )
                )

    def commit_and_sync(message: str) -> dict[str, str]:
        git("add", "-A")
        git("commit", "-m", message)
        result = manager.sync_repository_index(repo_id)
        assert result.action == "incremental_update", result.error
        return snapshot()

    try:
        initial = manager.sync_repository_index(repo_id, force_full=True)
        assert initial.action == "full_index", initial.error
        assert initial.readiness["coverage"]["unavailable_languages"] == ["typescript"]
        before = snapshot()
        assert before["first.js"] == "first" and "view.tsx" not in before
        available.add("typescript")
        grammar_cache.snapshot_availability()
        repaired = manager.sync_repository_index(repo_id)
        assert repaired.action == "incremental_update", repaired.error
        assert repaired.readiness["coverage"] == {"state": "complete"}
        baseline = snapshot()
        assert baseline["view.tsx"] == "View"
        for name in ("panel.jsx", "app.pyw"):
            (root / name).write_text(SOURCES[name])
        added = commit_and_sync("add JSX and PYW")
        assert added == {**baseline, "panel.jsx": "Panel", "app.pyw": "launch"}
        (root / "panel.jsx").rename(root / "renamed.JsX")
        (root / "app.pyw").write_text("def start(): pass\n")
        edited = commit_and_sync("rename JSX and change PYW")
        assert edited == {**baseline, "renamed.JsX": "Panel", "app.pyw": "start"}
        (root / "renamed.JsX").unlink()
        (root / "app.pyw").unlink()
        assert commit_and_sync("remove JSX and PYW") == baseline
    finally:
        dispatcher.shutdown()
        if manager.store_registry is not None:
            manager.store_registry.shutdown()
