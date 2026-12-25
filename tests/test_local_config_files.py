"""Local client configuration, and the keys it may hold, stays out of the repository."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Long enough to skip the short made-up keys in tests; none may contain EXAMPLE.
KEY_SHAPE = re.compile(
    r"\b(?:pa-|sk-|csk-|gsk_|hf_|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{32,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
)


def _tracked() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    return [name for name in listed.stdout.split("\0") if name]


def test_no_tracked_file_holds_a_provider_key():
    found = []
    for name in _tracked():
        path = ROOT / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if any("EXAMPLE" not in match.group() for match in KEY_SHAPE.finditer(text)):
            found.append(name)  # The file only: a failing test must not print the key.
    assert found == []


@pytest.mark.parametrize("name", [".mcp.json", ".mcp.json.backup", ".mcp.json.backup.1"])
def test_the_users_own_client_configuration_is_not_tracked(name):
    """The setup scripts write both files, with this machine's paths and any keys."""
    ignored = subprocess.run(["git", "check-ignore", "-q", "--no-index", name], cwd=ROOT)
    assert ignored.returncode == 0
    assert name not in _tracked()


def _choose(folder: Path, choice: str) -> subprocess.CompletedProcess:
    """Run the interactive setup in a folder that already has the user's own file."""
    shutil.copytree(ROOT / ".mcp.json.templates", folder / ".mcp.json.templates")
    (folder / ".mcp.json").write_text("mine")
    return _run_setup(folder, choice)


def _run_setup(folder: Path, choice: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(ROOT / "scripts" / "setup-mcp-json.sh"), "--interactive"],
        cwd=folder,
        input=f"{choice}\n",
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("choice", "template"),
    [
        ("2", "docker-minimal.json"),
        ("3", "docker-standard.json"),
        ("5", "native.json"),
        ("6", "wsl-docker.json"),
    ],
)
def test_interactive_setup_keeps_a_copy_of_the_users_file(tmp_path, choice, template):
    done = _choose(tmp_path, choice)
    assert done.returncode == 0, done.stderr
    installed = (tmp_path / ".mcp.json").read_text()
    assert installed == (ROOT / ".mcp.json.templates" / template).read_text()
    assert (tmp_path / ".mcp.json.backup").read_text() == "mine"


def test_another_setup_run_never_replaces_a_backup(tmp_path):
    """The first copy may be the only one of the user's own file."""
    _choose(tmp_path, "5")
    native = (tmp_path / ".mcp.json").read_text()
    for choice in ("2", "2", "2"):
        assert _run_setup(tmp_path, choice).returncode == 0
    (tmp_path / ".mcp.json").write_text("edited later")
    assert _run_setup(tmp_path, "5").returncode == 0

    minimal = (ROOT / ".mcp.json.templates" / "docker-minimal.json").read_text()
    copies = {path.name: path.read_text() for path in tmp_path.glob(".mcp.json.backup*")}
    assert copies == {
        ".mcp.json.backup": "mine",
        ".mcp.json.backup.1": native,
        ".mcp.json.backup.2": minimal,
        ".mcp.json.backup.3": "edited later",
    }


def test_interactive_setup_does_not_install_the_sidecar(tmp_path):
    """The published image cannot index or search as a sidecar; see docs/DOCKER_GUIDE.md."""
    done = _choose(tmp_path, "4")
    assert done.returncode == 1
    assert "sidecar cannot" in done.stdout
    assert (tmp_path / ".mcp.json").read_text() == "mine"


def test_both_setup_scripts_offer_the_same_choices_and_key():
    shell, powershell = (
        (ROOT / "scripts" / f"setup-mcp-json.{kind}").read_text() for kind in ("sh", "ps1")
    )
    menu = re.compile(r'(?:echo|Write-Host) "(\d\. (?:Auto|Docker -|Native|WSL)[^"]*)"')
    assert menu.findall(shell) == menu.findall(powershell) != []
    # The name that the templates pass on.
    assert "VOYAGE_API_KEY" in powershell and "VOYAGE_AI_API_KEY" not in shell + powershell


def test_generated_configuration_uses_the_registry_that_the_cli_uses():
    """A server with its own registry would not see what `repository register` adds."""
    for name in (".mcp.json.example", ".mcp.json.template"):
        assert "MCP_REPO_REGISTRY" not in (ROOT / name).read_text()
