"""Local client configuration, and the keys it may hold, stays out of the repository."""

import re
import subprocess
from pathlib import Path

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


def test_the_setup_scripts_backup_is_ignored():
    """scripts/setup-mcp-json.* copies the user's .mcp.json, with any keys, to this name."""
    ignored = subprocess.run(["git", "check-ignore", "-q", "--no-index", ".mcp.json.backup"], cwd=ROOT)
    assert ignored.returncode == 0
    assert ".mcp.json.backup" not in _tracked()
