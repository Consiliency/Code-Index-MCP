"""Release metadata assertions for the published v1.6.0 contract.

Published v1.6.0 (delivered acceptance partial) is PUBLISHED_VERSION. v1.2.0
through v1.5.0, including YANKED_VERSIONS, are yanked for an unbounded mcp;
v1.5.1 (caps mcp<2) stays installable.

Historical GARC soak target: v1.2.0-rc6.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
EXPECTED_VERSION = "1.6.0"
EXPECTED_TAG = "v1.6.0"
#: Latest published release (mcp 2.x SDK; delivered acceptance partial).
PUBLISHED_VERSION = "1.6.0"
#: Yanked releases the docs name; their mcp requirement has no upper bound.
YANKED_VERSIONS = ("1.5.0", "1.4.1", "1.2.0")
DOCKER_INSTALLERS = (
    "scripts/install-mcp-docker.sh",
    "scripts/install-mcp-docker.ps1",
)


@pytest.mark.parametrize(
    "case",
    ["version", "latest", "local", "missing", "malformed", "wrong_namespace", "invalid_selector"],
)
def test_docker_installer_pins_release_digest_without_tag_fallback(tmp_path, case):
    image = "ghcr.io/consiliency/code-index-mcp@sha256:" + "a" * 64
    response = image
    if case == "malformed":
        response = "ghcr.io/consiliency/code-index-mcp:latest"
    elif case == "wrong_namespace":
        response = "ghcr.io/another/image@sha256:" + "a" * 64
    selector = {"latest": "latest", "local": "local-smoke", "invalid_selector": "../wrong"}.get(
        case, EXPECTED_TAG
    )
    script = REPO / "scripts/install-mcp-docker.sh"
    command = r"""
set -e
source "$INSTALLER"
curl() { printf '%s\n' "$@" > curl-args; printf '%s\n' "$FIXTURE_REF"; return "$FETCH_EXIT"; }
docker() { printf '%s\n' "$@" >> docker-args; }
pull_image
setup_mcp_json
"""
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=tmp_path,
        env={
            **os.environ,
            "INSTALLER": str(script),
            "MCP_VARIANT": selector,
            "FIXTURE_REF": response,
            "FETCH_EXIT": "22" if case == "missing" else "0",
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    if case in {"missing", "malformed", "wrong_namespace", "invalid_selector"}:
        assert result.returncode != 0
        assert not (tmp_path / "docker-args").exists()
        assert not (tmp_path / ".mcp.json").exists()
        return
    assert result.returncode == 0, result.stderr
    expected = "ghcr.io/consiliency/code-index-mcp:local-smoke" if case == "local" else image
    calls = (tmp_path / "docker-args").read_text().splitlines()
    assert calls == (["image", "inspect", expected] if case == "local" else ["pull", expected])
    config = json.loads((tmp_path / ".mcp.json").read_text())
    assert config["mcpServers"]["code-index"] == {"command": "mcp-index", "args": ["stdio"]}
    if case != "local":
        url = (tmp_path / "curl-args").read_text().splitlines()[-1]
        selector_path = "latest/download" if case == "latest" else f"download/{EXPECTED_TAG}"
        assert url.endswith(f"/releases/{selector_path}/image-reference.txt")


def test_docker_launcher_registers_and_reuses_mounted_workspace(tmp_path):
    source = (REPO / "scripts/install-mcp-docker.sh").read_text()
    launcher = source.split("cat > /tmp/mcp-index << 'EOF'\n", 1)[1].split("\nEOF", 1)[0]
    launcher = launcher.replace("@MCP_IMAGE_REF@", "synthetic-image")
    script = tmp_path / "mcp-index"
    script.write_text(launcher)
    script.chmod(0o700)
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$DOCKER_ARGS"\n')
    docker.chmod(0o700)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "WORKSPACE": str(workspace),
        "MCP_REGISTRY_DIR": str(tmp_path / "registry"),
        "DOCKER_ARGS": str(tmp_path / "args"),
        "VOYAGE_API_KEY": "synthetic-voyage",
    }
    for command, suffix in (
        ("setup", ["repository", "register", "/workspace"]),
        ("stdio", ["index-it-mcp", "stdio"]),
    ):
        result = subprocess.run([str(script), command], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        args = (tmp_path / "args").read_text().splitlines()
        assert args[-len(suffix) :] == suffix
        assert args[args.index("--workdir") + 1] == "/workspace"
        assert f"{workspace}:/workspace" in args
        assert f"{tmp_path / 'registry'}:/app/.mcp" in args
        assert args[args.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
        # Docker takes the value from the environment; arguments show in the process list.
        assert "synthetic-voyage" not in "".join(args)
        assert ("VOYAGE_API_KEY" in args) == (command == "stdio")
        assert "HOME=/app/.mcp" in args
        assert "MCP_ENVIRONMENT=development" in args
        assert "MCP_REPO_REGISTRY=/app/.mcp/repository_registry.json" in args
        assert "MCP_WORKSPACE_ROOT=/workspace" in args
        assert "MCP_ALLOWED_ROOTS=/workspace" in args
    powershell = (REPO / "scripts/install-mcp-docker.ps1").read_text()
    for value in (
        "repository register /workspace",
        "--workdir /workspace",
        "MCP_REGISTRY_DIR=%WORKSPACE%\\.mcp-index\\docker-registry",
        "%MCP_REGISTRY_DIR%:/app/.mcp",
        "MCP_WORKSPACE_ROOT=/workspace",
        "MCP_ALLOWED_ROOTS=/workspace",
        "MCP_ENVIRONMENT=development",
        "HOME=/app/.mcp",
        "MCP_REPO_REGISTRY=/app/.mcp/repository_registry.json",
        "VOYAGE_API_KEY",
    ):
        assert value in powershell
    batch = powershell.split("$launcherContent = @'\n", 1)[1].split("\n'@", 1)[0]
    runs = batch.split("docker run ")[1:]
    assert len(runs) == 3
    for run in runs:
        invocation = run.split("%MCP_IMAGE_REF% index-it-mcp", 1)[0]
        for value in (
            "--workdir /workspace",
            "%WORKSPACE%:/workspace",
            "%MCP_REGISTRY_DIR%:/app/.mcp",
            "HOME=/app/.mcp",
            "MCP_REPO_REGISTRY=/app/.mcp/repository_registry.json",
            "MCP_WORKSPACE_ROOT=/workspace",
            "MCP_ALLOWED_ROOTS=/workspace",
            "%GIT_MOUNTS%",
        ):
            assert value in invocation
    assert 'git -C "%WORKSPACE%" rev-parse --path-format=absolute --git-common-dir' in batch
    assert "git rev-parse --local-env-vars" in batch
    assert 'DO SET "%%G="' in batch
    assert 'SET "WORKTREE_GIT_COMMON="' in batch
    assert 'SET "WORKTREE_GIT_DIR="' in batch
    assert "gitdir: /mcp-git/worktrees/%WORKTREE_NAME%" in batch
    assert "VOYAGE_AI_API_KEY" not in powershell


def test_docker_launcher_mounts_linked_git_worktree(tmp_path):
    source = _read_text("scripts/install-mcp-docker.sh")
    template = source.split("cat > /tmp/mcp-index << 'EOF'\n", 1)[1].split("\nEOF", 1)[0]
    launcher = tmp_path / "launcher"
    launcher.write_text(template.replace("@MCP_IMAGE_REF@", "synthetic-image"))
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repository)], check=True, capture_output=True)
    (repository / "sample.py").write_text("def sample():\n    return 1\n")
    subprocess.run(["git", "-C", str(repository), "add", "sample.py"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "sample",
        ],
        check=True,
        capture_output=True,
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "-C", str(repository), "worktree", "add", "-b", "linked", str(linked)],
        check=True,
        capture_output=True,
    )
    calls = tmp_path / "calls"
    common = (repository / ".git").resolve()
    pointer = tmp_path / "registry" / "worktree-pointer.git"
    for git_env in (
        {},
        {"GIT_DIR": "/dev/null"},
        {"GIT_COMMON_DIR": "/dev/null"},
        {"GIT_OBJECT_DIRECTORY": "/dev/null"},
        {"GIT_ALTERNATE_OBJECT_DIRECTORIES": "/dev/null"},
    ):
        result = subprocess.run(
            [
                "bash",
                "-c",
                'docker() { printf "%s\\n" "$@" > "$CALLS"; }; export -f docker; bash "$@"',
                "test",
                str(launcher),
                "setup",
            ],
            env={
                **os.environ,
                **git_env,
                "WORKSPACE": str(linked),
                "MCP_REGISTRY_DIR": str(tmp_path / "registry"),
                "CALLS": str(calls),
            },
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        args = calls.read_text().splitlines()
        assert f"{common}:/mcp-git:ro" in args
        assert f"{pointer}:/workspace/.git:ro" in args
        assert pointer.read_text() == "gitdir: /mcp-git/worktrees/linked\n"

    result = subprocess.run(
        [
            "bash",
            "-c",
            'docker() { printf "%s\\n" "$@" > "$CALLS"; }; export -f docker; bash "$@"',
            "test",
            str(launcher),
            "setup",
        ],
        env={
            **os.environ,
            "WORKSPACE": str(repository),
            "MCP_REGISTRY_DIR": str(tmp_path / "registry"),
            "CALLS": str(calls),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert f"{common}:/mcp-git:ro" in calls.read_text().splitlines()
    assert "MCP_GIT_COMMON_DIR=/mcp-git" in calls.read_text().splitlines()
    assert pointer.read_text() == "gitdir: /mcp-git/worktrees/linked\n"


@pytest.mark.parametrize(
    "args", [[], ["--version"], ["setup"], ["upgrade"], ["search", "two words"]]
)
def test_generated_docker_launcher_keeps_selected_digest(tmp_path, args):
    source = _read_text("scripts/install-mcp-docker.sh")
    template = source.split("cat > /tmp/mcp-index << 'EOF'\n", 1)[1].split("\nEOF", 1)[0]
    image = "ghcr.io/consiliency/code-index-mcp@sha256:" + "a" * 64
    launcher = tmp_path / "launcher"
    launcher.write_text(template.replace("@MCP_IMAGE_REF@", image))
    result = subprocess.run(
        [
            "bash",
            "-c",
            'docker() { printf "%s\\n" "$@" > "$CALLS"; }; export -f docker; bash "$@"',
            "test",
            str(launcher),
            *args,
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "CALLS": str(tmp_path / "calls"),
            "MCP_REGISTRY_DIR": str(tmp_path / "registry"),
            "MCP_VARIANT": "untrusted-tag",
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert image in calls and "untrusted-tag" not in calls
    if args == ["upgrade"]:
        assert calls == ["pull", image]
    elif args == ["setup"]:
        assert calls[calls.index(image) + 1 :] == [
            "index-it-mcp",
            "repository",
            "register",
            "/workspace",
        ]
    else:
        assert calls[calls.index(image) + 1 :] == ["index-it-mcp", *(args or ["stdio"])]


def _read_text(relative_path: str) -> str:
    return (REPO / relative_path).read_text()


def test_runtime_version_matches_stable_contract():
    import mcp_server

    assert mcp_server.__version__ == EXPECTED_VERSION, (
        f"mcp_server.__version__ is {mcp_server.__version__!r}, " f"expected {EXPECTED_VERSION!r}"
    )


def test_pyproject_version_matches_stable_contract():
    with (REPO / "pyproject.toml").open("rb") as f:
        data = tomllib.load(f)

    assert data["project"]["version"] == EXPECTED_VERSION


def test_python_distribution_identity_is_frozen():
    with (REPO / "pyproject.toml").open("rb") as f:
        data = tomllib.load(f)

    assert data["project"]["name"] == "index-it-mcp"
    assert data["project"]["scripts"]["mcp-index"] == "mcp_server.cli:cli"
    assert data["project"]["scripts"]["index-it-mcp"] == "mcp_server.cli:cli"
    assert "code-index-mcp" not in data["project"]["scripts"]


def test_lock_root_version_matches_release():
    lock = tomllib.loads(_read_text("uv.lock"))
    roots = [p for p in lock["package"] if p["name"] == "index-it-mcp"]
    assert len(roots) == 1
    assert roots[0]["version"] == EXPECTED_VERSION
    assert roots[0]["source"] == {"editable": "."}


def test_readme_distribution_identity_remains_stable():
    readme = _read_text("README.md")

    assert "**Python distribution**: `index-it-mcp`" in readme
    assert "**Container image**: `ghcr.io/consiliency/code-index-mcp`" in readme
    assert "docs/status/public-package-identity.md" in readme


def test_documented_publish_dispatch_binds_accepted_identity():
    import yaml

    readme = _read_text("README.md")
    section = readme.split("### Creating Releases", 1)[1].split("### Automatic", 1)[0]
    command = next(
        line
        for line in section.replace("\\\n", " ").splitlines()
        if line.startswith("gh workflow run")
    )
    arguments = shlex.split(command)
    fields = dict(
        arguments[index + 1].split("=", 1) for index, value in enumerate(arguments) if value == "-f"
    )
    workflow = yaml.safe_load(_read_text(".github/workflows/release-automation.yml"))
    inputs = (workflow.get("on") or workflow[True])["workflow_dispatch"]["inputs"]
    assert set(fields) <= set(inputs)
    assert fields["expected_commit"] == "$ACCEPTED_MERGE_COMMIT"
    assert fields["expected_tree"] == "$ACCEPTED_MERGE_TREE"
    assert fields["mode"] == "publish"
    assert fields["version"] == EXPECTED_TAG
    assert "GitHub SLSA attestations" not in readme
    assert "Automatic redaction of detected secrets" not in readme


def test_changelog_has_prepared_unpublished_contract_section():
    changelog = _read_text("CHANGELOG.md")

    section = changelog.split(f"## [{EXPECTED_VERSION}] - 2026-11-09", 1)[1].split("\n## [", 1)[0]
    assert "Prepared minor release" in section
    assert "`mcp>=2.2,<2.4`" in section
    assert "Code-Index-MCP#124" in section
    assert "does not imply publication" in section
    notes = section.split("### Upgrade notes", 1)[1]
    for expected in ("`mcp<2`", "PMCP 3.x", "2026-07-28", "re-tested", "never pruned"):
        assert expected in notes, expected
    follow_ups = section.split("### Known follow-ups", 1)[1]
    for issue in ("#133", "#134", "#121", "#117"):
        assert f"Consiliency/Code-Index-MCP{issue}" in follow_ups, issue


def test_runtime_mcp_requirement_is_bounded_to_the_mcp2_line():
    """The STDIO server runs on mcp 2.x and co-installs with pmcp 3.x (#124).

    1.5.0/1.4.1 declared an unbounded mcp>=1.0.0 and broke on mcp 2.x; 1.5.1
    capped mcp<2. After the port the requirement keeps a major upper bound.
    """
    project = tomllib.loads(_read_text("pyproject.toml"))["project"]
    # Capped below the first unverified minor: Server.middleware is provisional (#132 S1).
    assert "mcp>=2.2,<2.4" in project["dependencies"]
    from packaging.requirements import Requirement

    (mcp_requirement,) = [
        Requirement(dep) for dep in project["dependencies"] if Requirement(dep).name == "mcp"
    ]
    assert "2.3.0" in mcp_requirement.specifier
    assert "1.30.0" not in mcp_requirement.specifier
    assert "2.4.0" not in mcp_requirement.specifier
    lock = tomllib.loads(_read_text("uv.lock"))
    (mcp,) = [package for package in lock["package"] if package["name"] == "mcp"]
    assert mcp["version"].split(".")[0] == "2"


def test_release_workflow_separates_prepare_from_protected_main_publish():
    workflow = _read_text(".github/workflows/release-automation.yml")

    assert f"Exact version to prepare or publish (e.g., {EXPECTED_TAG})" in workflow
    assert f"default: '{EXPECTED_TAG}'" in workflow
    assert "default: 'prepare'" in workflow
    assert "prepare-release-pr:" in workflow
    assert "publish-release:" in workflow
    assert "inputs.mode == 'publish' && github.ref == 'refs/heads/main'" in workflow
    assert "Publication remains a separate protected-main workflow dispatch after merge" in workflow
    assert "gh workflow run" not in workflow
    assert 'grep -Fxq "version = \\"$VERSION_NO_V\\"" pyproject.toml' in workflow
    assert 'grep -Fxq "__version__ = \\"$VERSION_NO_V\\"" mcp_server/__init__.py' in workflow
    assert 'if [[ "$RELEASE_VERSION" == *-* ]]; then flags+=(--prerelease); fi' in workflow
    assert "verify-container:" in workflow
    assert "image-reference.txt" in workflow
    assert "imagetools create" not in workflow
    assert 'owner="${GITHUB_REPOSITORY_OWNER,,}"' in workflow
    assert "pypa/gh-action-pypi-publish@cef221092ed1bacb1cc03d23a2d87d1d172e277b" in workflow
    assert 'gh release create "$RELEASE_VERSION"' in workflow
    assert "--verify-tag" in workflow


def test_release_tag_is_not_reused_locally():
    result = subprocess.run(
        ["git", "tag", "-l", EXPECTED_TAG],
        capture_output=True,
        text=True,
        check=True,
    )
    if not result.stdout.strip():
        return

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    tag_commit = subprocess.run(
        ["git", "rev-parse", f"{EXPECTED_TAG}^{{commit}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # After publication, later commits descend from the released tag.
    released_ancestor = (
        subprocess.run(["git", "merge-base", "--is-ancestor", tag_commit, head]).returncode == 0
    )
    assert (
        tag_commit == head or released_ancestor
    ), f"{EXPECTED_TAG} already identifies a different source commit"


def test_installers_and_download_helper_match_stable_identity_contract():
    for relative_path in DOCKER_INSTALLERS:
        text = _read_text(relative_path)
        assert EXPECTED_TAG in text
        assert "local-smoke" in text
        assert "ghcr.io/consiliency/code-index-mcp" in text
        assert "latest" in text

    shell = _read_text("scripts/install-mcp-docker.sh")
    powershell = _read_text("scripts/install-mcp-docker.ps1")
    download_helper = _read_text("scripts/download-release.py")

    assert f'MCP_VARIANT="${{MCP_VARIANT:-{EXPECTED_TAG}}}"' in shell
    assert 'MCP_VARIANT="${MCP_VARIANT:-local-smoke}"' not in shell
    assert f'param(\n    [string]$Variant = "{EXPECTED_TAG}"' in powershell
    assert "SET MCP_IMAGE_REF=@MCP_IMAGE_REF@" in powershell
    assert 'IF "%MCP_VARIANT%"=="" SET MCP_VARIANT=local-smoke' not in powershell

    # local-smoke stays available as a selectable dev option (just not the default).
    assert "local-smoke" in shell
    assert "make release-smoke-container" in shell
    assert "local-smoke" in powershell
    assert "make release-smoke-container" in powershell

    assert "Versioned release image (requires publication)" in shell
    assert "Versioned release image (requires publication)" in powershell

    readme = _read_text("README.md")
    quick_start = readme.split("## 🚀 Quick Start", 1)[1].split("## Using Against Many Repos", 1)[0]
    assert "after protected-main publication" not in quick_start
    assert "published, signed image reference" in quick_start
    assert f"signed `v{PUBLISHED_VERSION}`" in quick_start
    assert "image-reference.txt" in quick_start
    for installer in (shell, powershell):
        assert "image-reference.txt" in installer
        assert "no tag fallback is permitted" in installer

    for expected in (
        "index_it_mcp-",
        "asset_kind",
        "wheel",
        "sdist",
        "CHANGELOG",
        "sbom",
        "ViperJuice/Code-Index-MCP",
    ):
        assert expected in download_helper


def test_active_docs_record_published_release_and_yanked_releases():
    for path in ("README.md", "docs/GETTING_STARTED.md", "docs/MCP_CONFIGURATION.md"):
        text = _read_text(path)
        assert "prepared candidate" not in text, path
        assert f"published `{PUBLISHED_VERSION}`" in text, path
        assert "partial" in text, path
        assert "yanked" in text, path
        for version in YANKED_VERSIONS:
            assert f"`{version}`" in text, (path, version)
        # 1.6.0 requires the mcp 2.x line; users must drop the old pin, never add it.
        assert "`mcp>=2.2,<2.4`" in text, path
        assert "remove any `mcp<2` pin" in text.lower(), path
        assert '"mcp<2"' not in text
        assert "unpinned" not in text
        assert "docs/operations/v13-release.md" in text or "operations/v13-release.md" in text
        assert "July 10, 2026 collision check" not in text


def test_index_management_workflow_uses_repo_scoped_indexes_for_ci_uploads():
    workflow = _read_text(".github/workflows/index-management.yml")

    assert ".mcp-index/current.db" in workflow
    assert ".mcp-index/.index_metadata.json" in workflow
    assert "python scripts/index-artifact-upload.py --method direct" not in workflow
    assert '[ -f "code_index.db" ] && [ -f ".index_metadata.json" ]' not in workflow
