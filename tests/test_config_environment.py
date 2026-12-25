"""Local env file loading in mcp_server.config.environment.

Regression coverage for Consiliency/Code-Index-MCP#141: the first get_env_var()
call loaded the tracked .env.native into os.environ for the rest of the test
process.
"""

import asyncio
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mcp_server.config import environment
from mcp_server.utils import grammar_cache
from tests.fixtures.multi_repo import build_temp_repo

SENTINEL = "MCP_DOTENV_REGRESSION_SENTINEL"


@pytest.fixture
def fake_checkout(tmp_path, monkeypatch):
    """A stand-in checkout root holding a .env.native, with the load not yet done."""
    (tmp_path / ".env.native").write_text(f"{SENTINEL}=from-dotenv\n")
    module_path = tmp_path / "mcp_server" / "config" / "environment.py"
    # load_local_env_files() derives the checkout root from the module's own path.
    monkeypatch.setattr(environment, "__file__", str(module_path))
    monkeypatch.setattr(environment, "_DOTENV_LOADED", False)
    # Restore os.environ exactly, including keys a load adds.
    with patch.dict(os.environ):
        os.environ.pop(SENTINEL, None)
        yield tmp_path


def test_test_process_does_not_load_checkout_env_files(monkeypatch):
    """tests/conftest.py keeps the real checkout's env files out of os.environ."""
    monkeypatch.setattr(environment, "_DOTENV_LOADED", False)
    before = dict(os.environ)

    environment.get_env_var("MCP_ENABLE_MULTI_REPO")

    assert os.environ["PYTHON_DOTENV_DISABLED"] == "1"
    assert dict(os.environ) == before
    assert environment._DOTENV_LOADED is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "t", "yes", "Y", " 1 "])
def test_get_env_var_leaves_environ_unchanged_when_dotenv_disabled(
    fake_checkout, monkeypatch, value
):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", value)
    before = dict(os.environ)

    assert environment.get_env_var(SENTINEL, "fallback") == "fallback"

    assert dict(os.environ) == before
    # Not latched: a later call with the switch cleared may still load.
    assert environment._DOTENV_LOADED is False


@pytest.mark.parametrize("value", [None, "", "0", "false", "no"])
def test_get_env_var_loads_checkout_env_files_when_not_disabled(fake_checkout, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    else:
        monkeypatch.setenv("PYTHON_DOTENV_DISABLED", value)

    assert environment.get_env_var(SENTINEL, "fallback") == "from-dotenv"

    assert os.environ[SENTINEL] == "from-dotenv"
    assert environment._DOTENV_LOADED is True


def test_disabled_load_can_be_enabled_later_in_the_process(fake_checkout, monkeypatch):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    assert environment.get_env_var(SENTINEL) is None

    monkeypatch.delenv("PYTHON_DOTENV_DISABLED")

    assert environment.get_env_var(SENTINEL) == "from-dotenv"


def test_process_environment_wins_over_checkout_env_files(fake_checkout, monkeypatch):
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    monkeypatch.setenv(SENTINEL, "from-process")

    assert environment.get_env_var(SENTINEL) == "from-process"


@pytest.fixture
def loading_checkout(fake_checkout, monkeypatch):
    """The stand-in checkout with loading on, as in a user's shell, and an empty home."""
    home = fake_checkout / "home"
    home.mkdir()
    # Found through the home folder; tests must not download grammars.
    monkeypatch.setenv(grammar_cache.CACHE_DIR_ENV, str(grammar_cache.resolve_cache_root()))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED")
    monkeypatch.delenv("MCP_REPO_REGISTRY", raising=False)
    return fake_checkout


def test_first_file_wins_and_exported_values_beat_them_all(loading_checkout, monkeypatch):
    monkeypatch.setenv("MCP_ORDER_A", "exported")
    for name in ("MCP_ORDER_B", "MCP_ORDER_C", "MCP_ORDER_D"):
        monkeypatch.delenv(name, raising=False)
    (loading_checkout / ".env.local").write_text("MCP_ORDER_A=local\nMCP_ORDER_B=local\n")
    (loading_checkout / ".env").write_text("MCP_ORDER_B=env\nMCP_ORDER_C=env\n")
    (loading_checkout / ".env.native").write_text("MCP_ORDER_C=native\nMCP_ORDER_D=native\n")

    environment.load_local_env_files()

    values = [os.environ[f"MCP_ORDER_{letter}"] for letter in "ABCD"]
    assert values == ["exported", "local", "env", "native"]


def test_register_and_sync_use_the_registry_from_the_checkouts_env_file(
    loading_checkout, monkeypatch, capsys, caplog
):
    from mcp_server.cli import cli

    monkeypatch.setenv("SEMANTIC_SEARCH_ENABLED", "false")

    (loading_checkout / ".env").write_text("MCP_REPO_REGISTRY=state/registry.json\n")
    registry = loading_checkout / "state" / "registry.json"
    repo, _ = build_temp_repo(loading_checkout, "sample", seed_files={"a.py": "x = 1\n"})
    # The repository being indexed may have its own .env; it has no say.
    (repo / ".env").write_text("MCP_REPO_REGISTRY=elsewhere.json\n")
    monkeypatch.chdir(repo)

    cli.main(["repository", "register", "."], standalone_mode=False)

    assert str(repo) in registry.read_text()
    assert f"{registry}, set in {loading_checkout / '.env'}" in caplog.text

    # A new process: nothing loaded yet.
    monkeypatch.setattr(environment, "_DOTENV_LOADED", False)
    monkeypatch.delenv("MCP_REPO_REGISTRY")
    capsys.readouterr()
    cli.main(["repository", "sync"], standalone_mode=False)
    assert "Indexed" in capsys.readouterr().out
    assert not (repo / "elsewhere.json").exists()
    assert not (loading_checkout / "home" / ".mcp" / "repository_registry.json").exists()


def test_exported_registry_beats_the_env_file(loading_checkout, monkeypatch):
    (loading_checkout / ".env").write_text("MCP_REPO_REGISTRY=state/registry.json\n")
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(loading_checkout / "mine.json"))
    assert environment.repo_registry_path() == loading_checkout / "mine.json"


@pytest.mark.parametrize("args", [["stdio"], ["serve"]])
def test_both_servers_start_with_the_same_files(loading_checkout, monkeypatch, args):
    from mcp_server.cli import cli, stdio_runner

    (loading_checkout / ".env.local").write_text("MCP_SERVER_PORT=8123\n")
    (loading_checkout / ".env").write_text("MCP_SERVER_PORT=9999\nMCP_REPO_REGISTRY=r.json\n")
    monkeypatch.delenv("MCP_SERVER_PORT", raising=False)
    seen = {}

    def started(*_args, **kwargs):
        seen.update(port=os.environ.get("MCP_SERVER_PORT"), given=kwargs.get("port"))
        seen["registry"] = os.environ.get("MCP_REPO_REGISTRY")

    monkeypatch.setattr("uvicorn.run", started)
    monkeypatch.setattr(stdio_runner, "run", started)
    cli.main(args, standalone_mode=False)

    assert (seen["port"], seen["registry"]) == ("8123", str(loading_checkout / "r.json"))
    if args == ["serve"]:
        assert seen["given"] == 8123


def test_embedded_stdio_server_loads_the_same_files(loading_checkout, monkeypatch):
    """scripts/cli/mcp_server_cli.py and embedders reach the server without the CLI group."""
    from mcp_server.cli import stdio_runner

    (loading_checkout / ".env.local").write_text("MCP_REPO_REGISTRY=r.json\n")

    class Stop(Exception):
        pass

    def started(**_kwargs):
        raise Stop(os.environ.get("MCP_REPO_REGISTRY"))

    monkeypatch.setattr(stdio_runner, "initialize_stateless_services", started)
    with pytest.raises(Stop, match="r.json"):
        asyncio.run(stdio_runner._serve())


def test_cli_script_uses_the_same_files(loading_checkout, monkeypatch):
    """`make semantic-setup` and docs/tools/cli-setup-reference.md start the CLI this way."""
    source = Path(__file__).resolve().parents[1] / "scripts" / "cli" / "mcp_cli.py"
    script = loading_checkout / "scripts" / "cli" / "mcp_cli.py"
    script.parent.mkdir(parents=True)
    shutil.copy(source, script)
    (loading_checkout / ".env.local").write_text("MCP_REPO_REGISTRY=state/registry.json\n")
    (loading_checkout / ".env").write_text("MCP_REPO_REGISTRY=other.json\n")
    repo, _ = build_temp_repo(loading_checkout, "sample", seed_files={"a.py": "x = 1\n"})
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", [str(script), "repository", "register", "."])

    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(script), run_name="__main__")

    assert exited.value.code == 0
    assert str(repo) in (loading_checkout / "state" / "registry.json").read_text()
    assert not (repo / "other.json").exists()


@pytest.mark.parametrize(
    ("exported", "expected"),
    [
        ({}, "127.0.0.1 8123 debug"),
        ({"PORT": "9000", "LOG_LEVEL": "WARNING"}, "127.0.0.1 9000 warning"),
    ],
)
def test_codex_launcher_uses_the_same_files(tmp_path, exported, expected):
    """The script that codex-setup.sh writes, with a stand-in for uvicorn."""
    root = Path(__file__).resolve().parents[1]
    checkout, elsewhere = tmp_path / "checkout", tmp_path / "elsewhere"
    config = checkout / "mcp_server" / "config"
    config.mkdir(parents=True)
    elsewhere.mkdir()
    (config.parent / "__init__.py").touch()
    (config / "__init__.py").touch()
    shutil.copy(environment.__file__, config / "environment.py")
    (checkout / "uvicorn.py").write_text(
        "def run(app, host, port, reload, log_level):\n    print(app, host, port, log_level)\n"
    )
    setup = (root / "codex-setup.sh").read_text(encoding="utf-8")
    script = re.search(r"cat > start-mcp-server\.sh << 'EOF'\n(.*?)^EOF$", setup, re.S | re.M)
    (checkout / "start-mcp-server.sh").write_text(script.group(1))
    # The list with spaces is from the .env that codex-setup.sh writes.
    (checkout / ".env").write_text(
        'PORT=8000\nHOST=127.0.0.1\nLOG_LEVEL=DEBUG\nCORS_ORIGINS=["http://a", "http://b"]\n'
    )
    (checkout / ".env.local").write_text("PORT=8123\n")
    (elsewhere / ".env").write_text("HOST=elsewhere\n")

    done = subprocess.run(
        ["bash", str(checkout / "start-mcp-server.sh")],
        cwd=elsewhere,
        env={"PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.defpath}", **exported},
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == f"mcp_server.gateway:app {expected}"


def test_standard_image_ignores_the_indexed_repositorys_env_file(tmp_path):
    """Its entrypoint script, with a folder in place of /workspace."""
    dockerfile = Path(__file__).resolve().parents[1] / "docker/dockerfiles/Dockerfile.standard"
    text = dockerfile.read_text(encoding="utf-8")
    script = re.search(r"^RUN echo '(.*?)' > /app/docker-entrypoint\.sh", text, re.S | re.M)
    # Docker drops comment lines and joins the rest; echo then expands the line ends.
    lines = [line for line in script.group(1).split("\n") if not line.startswith("# ")]
    entrypoint = tmp_path / "entrypoint.sh"
    entrypoint.write_text(
        "\n".join(line.removesuffix("\\n\\") for line in lines).replace("/workspace", str(tmp_path))
    )
    (tmp_path / ".env").write_text(f"{SENTINEL}=repository\nLOG_LEVEL=repository\n")
    given = {"LOG_LEVEL": "given", "VOYAGE_API_KEY": "given", "SEMANTIC_SEARCH_ENABLED": "true"}

    done = subprocess.run(
        ["bash", str(entrypoint), "env"],
        env={"PATH": os.defpath, **given},
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert done.returncode == 0, done.stderr
    seen = dict(line.split("=", 1) for line in done.stdout.splitlines())
    assert SENTINEL not in seen
    assert {name: seen[name] for name in given} == given
