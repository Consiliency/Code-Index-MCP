"""First run from a source checkout, with its env files loaded as a user's shell would.

tests/conftest.py turns env file loading off for every other test, so a value in the
tracked .env.native that only works on one machine is invisible to them.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

from mcp_server.utils import grammar_cache
from tests.fixtures.multi_repo import build_temp_repo

ROOT = Path(__file__).resolve().parents[1]

# The group behind the `mcp-index` command. `python -m mcp_server.cli` is a smaller one
# without `repository`.
CLI = "from mcp_server.cli import cli; cli()"

SEARCH = """
import sys
from mcp_server.client import open_client
from mcp_server.client_types import ClientSearchOptions

with open_client(workspace_root=sys.argv[1]) as client:
    result = client.search_code(ClientSearchOptions(query="larchmarker"))
print("FILES", [match.file for match in result.results], result.code, result.message)
"""

# Prints what the loaded env files leave behind for the settings a user may have set.
LOAD = """
import os
from mcp_server.config.environment import load_local_env_files

load_local_env_files()
print(os.environ["SEMANTIC_SEARCH_ENABLED"], os.environ["MCP_REPO_REGISTRY"])
"""


@pytest.fixture
def user_env(tmp_path):
    """A new user's environment: empty home, no settings, env files on."""
    home = tmp_path / "home"
    home.mkdir()
    # The home is new but the parser cache is not: tests must not download grammars.
    grammars = {grammar_cache.CACHE_DIR_ENV: str(grammar_cache.resolve_cache_root())}
    if libs := os.environ.get(grammar_cache.LIBS_DIR_ENV):
        grammars[grammar_cache.LIBS_DIR_ENV] = libs
    return {
        **grammars,
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "PYTHONPATH": str(ROOT),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "MCP_MAX_PLUGIN_WORKERS": "1",
        # A developer's own .env.local or .env must not decide these tests, and a
        # lexical first run needs no model provider.
        "SEMANTIC_SEARCH_ENABLED": "false",
    }


def run(env, cwd, *args):
    done = subprocess.run(
        [sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def test_register_sync_and_search_with_env_files_on(tmp_path, user_env):
    repo, _ = build_temp_repo(
        tmp_path, "sample", seed_files={"note.py": "def larchmarker():\n    return 1\n"}
    )

    run(user_env, repo, "-c", CLI, "repository", "register", ".")
    assert "Indexed" in run(user_env, repo, "-c", CLI, "repository", "sync")
    assert "note.py" in run(user_env, repo, "-c", SEARCH, str(repo))

    # .mcp-index/ is ignored; anything else is litter, such as mcp_server.log.
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert status.stdout == ""


def test_users_own_environment_wins_over_env_files(tmp_path, user_env):
    user_env["MCP_REPO_REGISTRY"] = str(tmp_path / "mine.json")
    assert run(user_env, tmp_path, "-c", LOAD).split() == ["false", str(tmp_path / "mine.json")]


def test_tracked_native_file_sets_nothing_machine_specific():
    values = dotenv_values(ROOT / ".env.native")
    assert "MCP_ENABLE_MULTI_REPO" not in values
    assert not [key for key, value in values.items() if "/" in (value or "")]


@pytest.fixture
def setup_environment(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "setup_environment", ROOT / "scripts" / "setup_environment.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "project_root", tmp_path)
    return module


def test_setup_script_writes_machine_paths_only_to_the_ignored_file(setup_environment, tmp_path):
    setup_environment.setup_docker_env()
    setup_environment.setup_native_env()

    assert [path.name for path in tmp_path.iterdir()] == [".env.local"]
    values = dotenv_values(tmp_path / ".env.local")
    assert values["MCP_WORKSPACE_ROOT"]
    assert not {"MCP_ENABLE_MULTI_REPO", "MCP_REPO_REGISTRY"} & set(values)


def test_setup_script_keeps_an_existing_local_file(setup_environment, tmp_path):
    (tmp_path / ".env.local").write_text("EXAMPLE_KEY=mine\n")
    setup_environment.setup_native_env()
    assert (tmp_path / ".env.local").read_text() == "EXAMPLE_KEY=mine\n"


def test_setup_script_does_not_override_the_users_dotenv(setup_environment, tmp_path):
    """.env.local loads before .env, so a generated default there would win."""
    (tmp_path / ".env").write_text("MCP_INDEX_STORAGE_PATH=/mine\n")
    setup_environment.setup_native_env()
    values = dotenv_values(tmp_path / ".env.local")
    assert "MCP_INDEX_STORAGE_PATH" not in values
    assert values["MCP_DATA_PATH"]


def test_setup_script_keeps_the_previous_client_configuration(setup_environment, tmp_path):
    shutil.copy(ROOT / ".mcp.json.template", tmp_path)
    config, backup = tmp_path / ".mcp.json", tmp_path / ".mcp.json.backup"
    config.write_text("mine")
    assert setup_environment.setup_mcp_config(force=True)
    assert "MCP_REPO_REGISTRY" not in config.read_text()
    config.write_text("edited later")
    assert setup_environment.setup_mcp_config(force=True)
    assert backup.read_text() == "mine"
    assert (tmp_path / ".mcp.json.backup.1").read_text() == "edited later"


def test_setup_script_reports_the_registry_that_the_cli_uses(monkeypatch, tmp_path):
    from mcp_server.core.path_utils import PathUtils
    from mcp_server.storage.repository_registry import RepositoryRegistry

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MCP_REPO_REGISTRY")
    assert PathUtils.get_repo_registry_path() == RepositoryRegistry().registry_path
