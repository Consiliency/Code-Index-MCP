import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent


def test_changelog_has_rc1_section():
    """Assert CHANGELOG contains [1.2.0-rc1] with date in YYYY-MM-DD format."""
    changelog_path = Path(__file__).parent.parent / "CHANGELOG.md"
    content = changelog_path.read_text()
    assert re.search(
        r"^## \[1\.2\.0-rc1\] — \d{4}-\d{2}-\d{2}$", content, re.MULTILINE
    ), "CHANGELOG missing [1.2.0-rc1] section with date"


def test_changelog_has_rc5_public_alpha_recut_section():
    """Assert CHANGELOG contains the P34 rc5 public-alpha recut section."""
    changelog_path = Path(__file__).parent.parent / "CHANGELOG.md"
    content = " ".join(changelog_path.read_text().split())
    assert "## [1.2.0-rc5] — 2026-04-23" in content
    for expected in (
        "P27-P33",
        "P34",
        "many unrelated repositories",
        "one registered worktree",
        "tracked/default branch",
        "index_unavailable",
        "safe_fallback",
        "native_search",
    ):
        assert expected in content


def test_changelog_unreleased_collects_entries_above_the_packaged_version():
    """Entries wait in [Unreleased], above the section of the version in pyproject.toml."""
    content = (ROOT / "CHANGELOG.md").read_text()
    versions = re.findall(r"^## \[([^\]]+)\]", content, re.MULTILINE)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert versions[:2] == ["Unreleased", project["version"]]
    assert versions.count("Unreleased") == 1

    unreleased = content.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    headings = re.findall(r"^### (.+)$", unreleased, re.MULTILINE)
    kinds = {"Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"}
    assert set(headings) <= kinds and len(headings) == len(set(headings))
    assert all(re.search(r"^- ", body, re.M) for body in unreleased.split("\n### ")[1:])


_RELEASE = "## [9.8.7] - 2026-01-02\n\n### Fixed\n\n- Shipped.\n"


@pytest.mark.parametrize(
    "unreleased,released,refusal",
    [
        ("", _RELEASE, None),
        ("[Unreleased]: # placeholder\n", _RELEASE, None),
        ("### Fixed\n\n- Left behind.\n", _RELEASE, "line=5::[Unreleased] is not empty"),
        ("- Left behind.\n", _RELEASE, "[Unreleased] is not empty"),
        ("+ Left behind.\n", _RELEASE, "[Unreleased] is not empty"),
        ("1. Left behind.\n", _RELEASE, "[Unreleased] is not empty"),
        ("#### Left behind\n", _RELEASE, "[Unreleased] is not empty"),
        ("**Left behind**\n", _RELEASE, "[Unreleased] is not empty"),
        ("Left behind in a paragraph.\n", _RELEASE, "[Unreleased] is not empty"),
        ("## Left behind\n", _RELEASE, "[Unreleased] is not empty"),
        ("", _RELEASE.replace("9.8.7", "9.8.6"), "No section for release 9.8.7"),
        ("", _RELEASE.replace("9.8.7", "9x8.7"), "No section for release 9.8.7"),
    ],
)
def test_release_preparation_requires_an_emptied_unreleased_section(
    tmp_path, unreleased, released, refusal
):
    """The release cut, not every commit, must leave [Unreleased] empty."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/release-automation.yml").read_text())
    (script,) = [
        step["run"]
        for step in workflow["jobs"]["prepare-release-pr"]["steps"]
        if step.get("name") == "Validate release notes"
    ]
    (tmp_path / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Unreleased]\n\n{unreleased}\n{released}"
    )
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "RELEASE_VERSION": "v9.8.7"},
        capture_output=True,
        text=True,
    )
    if refusal is None:
        assert (result.returncode, result.stdout) == (0, "")
    else:
        assert result.returncode == 1 and result.stdout.startswith("::error file=CHANGELOG.md")
        assert refusal in result.stdout
    assert not result.stderr


def test_sandbox_has_p18_upgrade_link():
    """Assert docs/security/sandbox.md contains reference to p18-upgrade.md."""
    sandbox_path = Path(__file__).parent.parent / "docs" / "security" / "sandbox.md"
    content = sandbox_path.read_text()
    assert "p18-upgrade.md" in content, "sandbox.md missing link to p18-upgrade.md"
