"""TypeScript files are indexed whatever a tsconfig.json says (Consiliency/Code-Index-MCP#225)."""

from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from mcp_server.plugins.plugin_set_registry import logger as probe_logger
from mcp_server.plugins.typescript_plugin.plugin import Plugin as TypeScriptPlugin
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo

STRICT = '{"compilerOptions": {"strict": true}}'

#: The files of each repository. ``Area`` in ``src/area.ts`` has to be found in its file.
CASES = {
    "smallest": {"tsconfig.json": STRICT, "src/area.ts": "export interface Area { x: 1 }\n"},
    "include_and_exclude": {
        "tsconfig.json": '{"include": ["src"], "exclude": ["**/*.test.ts", "src/old.ts"]}',
        "src/area.ts": "export interface Area { x: 1 }\n",
        "src/view.tsx": "export const View = () => <p>shown</p>;\n",
        "src/area.test.ts": "export class AreaTest {}\n",
        "src/old.ts": "export enum Old { A }\n",
        "scripts/release.ts": "export function release() {}\n",
    },
    "files_only": {
        "tsconfig.json": '{"files": ["src/area.ts"], "include": []}',
        "src/area.ts": "export interface Area { x: 1 }\n",
        "src/other.ts": "export class Other {}\n",
    },
    "npm_extends": {
        "tsconfig.json": '{"extends": "@sindresorhus/tsconfig", "include": ["src", "test"]}',
        "src/area.ts": "export interface Area { x: 1 }\n",
        "test/main.ts": "export class Main {}\n",
    },
    "extends_list_with_comments": {
        "tsconfig.json": '{\n  // Both.\n  "extends": ["./base.json", "@tsconfig/node20"],\n}\n',
        "base.json": '{"extends": "./tsconfig.json"}',
        "src/area.ts": "export interface Area { x: 1 }\n",
    },
    "broken": {
        "tsconfig.json": '{"include": 7, "extends": {}, ',
        "src/area.ts": "export interface Area { x: 1 }\n",
    },
    "wrong_types": {
        "tsconfig.json": '{"include": 7, "extends": {}, "compilerOptions": []}',
        "src/area.ts": "export interface Area { x: 1 }\n",
    },
    "monorepo": {
        "tsconfig.json": '{"files": [], "references": [{"path": "packages/web"}]}',
        "tsconfig.base.json": '{"compilerOptions": {"paths": {"@core": ["packages/core/src"]}}}',
        "packages/core/tsconfig.json": '{"extends": "../../tsconfig.base.json"}',
        "packages/core/src/core.ts": "export class Core {}\n",
        "packages/web/tsconfig.json": '{"extends": "@acme/tsconfig/web.json", "include": ["src"]}',
        "packages/web/src/web.tsx": "export const Web = () => <b/>;\n",
        "packages/web/vite.config.ts": "export const config = 1;\n",
        "src/area.ts": "export interface Area { x: 1 }\n",
    },
}
#: The first symbol of each file above.
SYMBOLS = {
    "area.ts": "Area",
    "view.tsx": "View",
    "area.test.ts": "AreaTest",
    "old.ts": "Old",
    "release.ts": "release",
    "other.ts": "Other",
    "main.ts": "Main",
    "core.ts": "Core",
    "web.tsx": "Web",
    "vite.config.ts": "config",
    "plain.js": "plain",
}


def _commit(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    for args in (["add", "-A"], ["commit", "-qm", "change"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.mark.parametrize("case", CASES)
def test_settings_do_not_keep_a_file_out(tmp_path, monkeypatch, case):
    """A real build with the sandbox on, where the plugin may not read the settings file."""
    monkeypatch.delenv("MCP_PLUGIN_SANDBOX_DISABLE", raising=False)
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")
    warnings: list[tuple] = []
    monkeypatch.setattr(probe_logger, "warning", lambda *args: warnings.append(args))
    repo, repo_id = build_temp_repo(
        tmp_path, "repo", seed_files={".gitignore": ".mcp-index/\ngenerated/\n"}
    )
    files = {**CASES[case], "lib/plain.js": "export function plain() {}\n"}
    _commit(repo, {**files, "generated/made.ts": "export class Made {}\n"})
    sources = {name for name in files if not name.endswith(".json")}

    with boot_test_server(tmp_path, [repo], seed_indexes=False) as handle:

        def lookup(symbol: str) -> dict:
            arguments = {"repository": str(repo), "symbol": symbol}
            return handle.call_tool("symbol_lookup", arguments)

        manager = handle.repo_resolver._index_manager
        try:
            result = manager.sync_repository_index(repo_id)
            assert result.action == "full_index", result.error
            assert result.readiness["coverage"] == {"state": "complete"}
            for name in sources:
                found = lookup(SYMBOLS[Path(name).name])
                assert (found.get("defined_in"), found.get("line")) == (str(repo / name), 1)
            with closing(sqlite3.connect(handle.registry.get(repo_id).index_path)) as conn:
                text = "SELECT relative_path FROM fts_code t JOIN files f ON f.id = t.file_id"
                assert {row[0] for row in conn.execute(text)} == sources
            assert lookup("Made")["result"] == "not_found"  # Git ignores it.

            _commit(repo, {"src/area.ts": "\nexport interface Surface { x: 1 }\n"})
            result = manager.sync_repository_index(repo_id)
            assert result.error is None
            found = lookup("Surface")
            assert (found["defined_in"], found["line"]) == (str(repo / "src/area.ts"), 2)
            assert lookup("Area")["result"] == "not_found"
        finally:
            handle.dispatcher.shutdown()
            handle.store_registry.shutdown()
    assert warnings == []


def test_direct_calls_ignore_the_settings_too(tmp_path, monkeypatch):
    """The start, ``getDefinition`` and ``findReferences`` walk the folder themselves."""
    for name, text in {
        "web/tsconfig.json": '{"include": ["src"], "exclude": ["scripts/*"]}',
        "web/scripts/release.ts": "export function release() {}\n",
    }.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MCP_SKIP_PLUGIN_PREINDEX", "true")
    plugin = TypeScriptPlugin()
    assert plugin.getDefinition("release")["defined_in"].endswith("release.ts")
    assert [Path(found.file).name for found in plugin.findReferences("release")] == ["release.ts"]

    monkeypatch.delenv("MCP_SKIP_PLUGIN_PREINDEX")
    assert [Path(hit["file"]).name for hit in TypeScriptPlugin().search("release")] == [
        "release.ts"
    ]
