"""The workflow that mcp-index-kit/install.sh writes builds an index with today's commands."""

import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from mcp_server.utils import grammar_cache

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("checkout", ["branch", "pull request"])
def test_build_step_produces_a_shareable_index(tmp_path, checkout):
    repo, home, bin_dir = (tmp_path / name for name in ("repo", "home", "bin"))
    for folder in (repo, home, bin_dir):
        folder.mkdir()
    command = bin_dir / "mcp-index"
    command.write_text(f"#!{sys.executable}\nfrom mcp_server.cli import cli\ncli()\n")
    command.chmod(0o755)
    grammars = {
        grammar_cache.CACHE_DIR_ENV: grammar_cache.resolve_cache_root(),
        grammar_cache.LIBS_DIR_ENV: grammar_cache.libs_dir(),
    }
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
        "HOME": str(home),
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHON_DOTENV_DISABLED": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "MCP_ALLOWED_ROOTS": str(tmp_path),
        **{name: str(path) for name, path in grammars.items() if path is not None},
    }

    def run(*args, **more):
        result = subprocess.run(
            args,
            cwd=repo,
            env={**env, **more},
            input="n",
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    run("git", "init", "-q", "-b", "main")
    run("git", "remote", "add", "origin", "https://github.com/example/project.git")
    run("git", "config", "user.name", "Test")
    run("git", "config", "user.email", "test@example.invalid")
    (repo / "hello.py").write_text("def hello():\n    return 1\n")
    run("bash", str(ROOT / "mcp-index-kit" / "install.sh"))
    run("git", "add", ".")
    run("git", "commit", "-q", "-m", "first")
    if checkout == "pull request":  # actions/checkout leaves no local branch
        run("git", "checkout", "-q", "--detach")
        run("git", "branch", "-D", "main")

    workflow = yaml.safe_load((repo / ".github" / "workflows" / "mcp-index.yml").read_text())
    steps = workflow["jobs"]["index-management"]["steps"]
    build = next(step for step in steps if step.get("name") == "Build Index")
    run("bash", "-e", "-c", build["run"], **build.get("env", {}))

    event = "pull_request" if checkout == "pull request" else "push"
    wanted = {None, f"github.event_name {'==' if event != 'push' else '!='} 'pull_request'"}
    uploads = [step for step in steps if "upload-artifact" in step.get("uses", "")]
    (upload,) = [step for step in uploads if step.get("if") in wanted]
    # The downloader takes these prefixes for candidates, and it tries only a few of them.
    assert not upload["with"]["name"].startswith(("index-", "mcp-index-"))
    archive, metadata = (repo / name for name in upload["with"]["path"].split())
    with tarfile.open(archive) as packed:
        assert "current.db" in packed.getnames()
    assert json.loads(metadata.read_text())["commit"] == run("git", "rev-parse", "HEAD")


@pytest.mark.parametrize("status", [0, 1])
def test_download_script_leaves_the_work_to_the_command(tmp_path, status):
    """It must not fetch or unpack anything itself, and must pass a refusal on."""
    calls = tmp_path / "calls"
    programs = tmp_path / "bin"
    programs.mkdir()
    for name, code in {"mcp-index": status, "gh": 0, "tar": 0, "unzip": 0, "curl": 0}.items():
        program = programs / name
        program.write_text(f'#!/bin/sh\necho {name} "$@" >> "{calls}"\nexit {code}\n')
        program.chmod(0o755)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    result = subprocess.run(
        ["bash", str(ROOT / "mcp-index-kit" / "templates" / "download-index.sh")],
        cwd=repo,
        env={**os.environ, "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == status
    assert calls.read_text().splitlines() == ["mcp-index artifact pull --latest"]
    assert not (repo / ".mcp-index").exists()


def test_the_installer_is_the_only_source_of_the_workflow():
    kit = ROOT / "mcp-index-kit"
    sources = [
        path.relative_to(kit).as_posix()
        for path in kit.rglob("*")
        if path.is_file() and "actions/checkout@" in path.read_text(encoding="utf-8")
    ]
    assert sources == ["install.sh"]


def test_workflow_token_and_cleanup(tmp_path):
    """The installed workflow gets few permissions and also deletes archives with the old name."""
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    install = ["bash", str(ROOT / "mcp-index-kit" / "install.sh")]
    subprocess.run(
        install, cwd=tmp_path, check=True, input=b"n", stdout=subprocess.DEVNULL, timeout=60
    )
    text = (tmp_path / ".github" / "workflows" / "mcp-index.yml").read_text()
    workflow = yaml.safe_load(text)
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read"}
    granted = {name: job["permissions"] for name, job in jobs.items() if "permissions" in job}
    assert granted == {"cleanup-old-artifacts": {"actions": "write"}}
    steps = jobs["index-management"]["steps"]
    (checkout,) = [step for step in steps if "actions/checkout" in step.get("uses", "")]
    assert checkout["with"]["persist-credentials"] is False

    names = [step["with"]["name"] for step in steps if "upload-artifact" in step.get("uses", "")]
    script = jobs["cleanup-old-artifacts"]["steps"][0]["with"]["script"]
    (prefixes,) = re.findall(r"\[([^]]*)\]\.some\(prefix => artifact\.name\.startsWith", script)
    prefixes = tuple(re.findall(r"'([^']+)'", prefixes))
    assert len(names) == 2 and all(name.startswith(prefixes) for name in names)
    assert "mcp-index-0123abc".startswith(prefixes)


@pytest.mark.parametrize("arguments", [[], ["--validate"]])
def test_push_of_the_kit_says_that_it_uploads_nothing(tmp_path, arguments):
    index = tmp_path / ".mcp-index" / "code_index.db"
    index.parent.mkdir()
    index.write_bytes(b"index")
    result = subprocess.run(
        [sys.executable, str(ROOT / "mcp-index-kit" / "scripts" / "cli.py"), "push", *arguments],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1
    assert "Nothing was uploaded" in result.stderr
    assert "✓" not in result.stdout + result.stderr
    assert [path.name for path in tmp_path.iterdir()] == [".mcp-index"]
