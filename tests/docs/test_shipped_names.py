"""Shipped files and user documents use the project's own image and package."""

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
IMAGE = "ghcr.io/consiliency/code-index-mcp"
PACKAGE = "index-it-mcp"
OWNERS = {"consiliency", "viperjuice"}
PATTERNS = (
    ".mcp.json.docker",
    ".mcp.json.templates/*",
    ".devcontainer/*",
    "docker-build-commands.sh",
    "docker-compose*.yml",
    "docker/**/*",
    "k8s/*",
    "mcp-index-kit/**/*",
    "scripts/**/*.ps1",
    "scripts/**/*.sh",
)
DOCUMENTS = ("*.md", "docs/**/*.md", "docker/**/*.md", "mcp-index-kit/**/*.md")
RELEASE_RECORD = "docs/operations/v13-release.md"
# Only these files may use the short names, for images that they build locally.
LOCAL_BUILD_FILES = {
    "docker-build-commands.sh",
    "docker/dockerfiles/Dockerfile.standard",
    "docker/dockerfiles/Dockerfile.full",
}
LOCAL_BUILD_IMAGES = {"mcp-index:minimal", "mcp-index:standard", "mcp-index:full"}

IMAGE_REF = re.compile(r"[\w./-]*(?:code-index-mcp|mcp-index)(?::[\w.-]+|@sha256:[0-9a-f]{64})")
INSTALL = re.compile(
    r"\b(?:pip3?|pipx|uvx|npm|npx|pnpm|yarn)\b[^\n|&;]*?"
    r"[ '\"]((?:code-index|mcp-index|index-it)[\w-]*)"
)
REPOSITORY = re.compile(
    r"(?:github|raw\.githubusercontent)\.com/([^/\s\"']+)/(?:code-index-mcp|mcp-index)", re.I
)
INSTALL_COMMAND = re.compile(
    r"\b(?:(?:pip3?|pipx|npm|pnpm|yarn|go|cargo|brew|uv tool)[ ]+(?:install|add|i|get)|npx|uvx)"
    r"[ ]([^\n|&;`#]*)"
)
DIGEST = re.compile(rf"{re.escape(IMAGE)}@(sha256:[0-9a-f]{{64}})")
PLACEHOLDER_OWNER = re.compile(r"\byour-?(?:org|user-?name)/", re.I)


def _read(patterns: tuple[str, ...]) -> dict[str, str]:
    paths = {path for pattern in patterns for path in REPO.glob(pattern) if path.is_file()}
    texts = {}
    for path in sorted(paths):
        try:
            texts[str(path.relative_to(REPO))] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
    return texts


def _foreign_names(text: str, local_images: frozenset[str] | set[str] = frozenset()) -> list[str]:
    images = [m.group() for m in IMAGE_REF.finditer(text)]
    found = [i for i in images if i not in local_images and not _is_own_image(i)]
    found += [m.group(1) for m in INSTALL.finditer(text) if m.group(1) != PACKAGE]
    found += [m.group() for m in REPOSITORY.finditer(text) if m.group(1).lower() not in OWNERS]
    found += PLACEHOLDER_OWNER.findall(text)
    return found


def _foreign_installs(text: str) -> list[str]:
    """Return packages in install commands that carry an MCP or index name but are not ours."""
    found = []
    for command in INSTALL_COMMAND.finditer(text):
        for word in command.group(1).split():
            word = word.strip("'\"(),.")
            name = re.split(r"[\[=<>~!]", word, maxsplit=1)[0]
            own = name in {PACKAGE, "mcp"} or re.fullmatch(r"[\w./-]*index_it_mcp-[^/]*\.whl", word)
            if re.search(r"mcp|code-index|index-it", name, re.I) and not own:
                found.append(word)
    return found


def _is_own_image(reference: str) -> bool:
    # A shell default such as ${MCP_DOCKER_IMAGE:-image} leaves a leading "-".
    name = re.split(r"[:@]", reference, maxsplit=1)[0]
    return name.lstrip("-") == IMAGE


def test_shipped_files_name_only_our_image_package_and_repository():
    files = _read(PATTERNS)
    assert ".mcp.json.templates/docker-standard.json" in files
    assert "mcp-index-kit/hooks/post-commit" in files
    assert LOCAL_BUILD_FILES <= files.keys()
    found = {}
    for path, text in files.items():
        local = LOCAL_BUILD_IMAGES if path in LOCAL_BUILD_FILES else set()
        if names := _foreign_names(text, local):
            found[path] = names
    assert found == {}


def test_documents_install_only_our_package():
    # docs/status records past decisions, including names that were considered.
    files = {p: t for p, t in _read(DOCUMENTS).items() if not p.startswith("docs/status/")}
    assert {"SECURITY.md", "README.md", "docs/api/API-REFERENCE.md"} <= files.keys()
    found = {path: names for path, text in files.items() if (names := _foreign_installs(text))}
    assert found == {}


def test_docker_client_templates_pin_the_published_image():
    for path in (REPO / ".mcp.json.docker", *(REPO / ".mcp.json.templates").glob("*.json")):
        servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
        for server in servers.values():
            command = " ".join([server["command"], *server["args"]])
            if "docker run" in command:
                assert DIGEST.search(command), path.name


def test_pinned_digests_match_the_newest_release_record():
    record = (REPO / RELEASE_RECORD).read_text(encoding="utf-8")
    # The record lists the newest release first.
    published = re.search(rf"^\| Image \| `{DIGEST.pattern}` \|$", record, re.M)
    assert published
    pinned = {path: set(DIGEST.findall(text)) for path, text in _read(PATTERNS).items()}
    pinned = {path: digests for path, digests in pinned.items() if digests}
    assert "k8s/deployment.yaml" in pinned
    assert set().union(*pinned.values()) == {published.group(1)}, pinned


def test_check_recognises_foreign_names():
    for text in (
        "image: ${MCP_DOCKER_IMAGE:-mcp-index:minimal}",
        "DOCKER_IMAGE=$DOCKER_REGISTRY/your-org/code-index-mcp",
        '"ghcr.io/example/mcp-index:standard"',
        "image: code-index-mcp:latest",
        "npm install -g mcp-index-tools",
        "pip install code-index-mcp",
        "git clone https://github.com/example/Code-Index-MCP.git",
    ):
        assert _foreign_names(text), text
    for text in (
        f"docker run {IMAGE}:local-smoke mcp-index stdio",
        "pip install 'index-it-mcp[rerank]'",
        "-v ${HOME}/.mcp-index:/app/.mcp-index",
    ):
        assert _foreign_names(text) == [], text


def test_check_recognises_foreign_installs():
    for text in (
        "pip install example-mcp-client",
        "npm install @example/mcp-client",
        "go get example.com/mcp-client",
        "uvx mcp-index",
        "npm install -g mcp-index-tools",
    ):
        assert _foreign_installs(text), text
    for text in (
        "python -m pip install 'index-it-mcp[rerank]==1.6.0'",
        "python -m pip install dist/index_it_mcp-1.6.0-py3-none-any.whl",
        "`pip install index-it-mcp==1.6.0` works next to PMCP",
        "brew install --cask docker",
    ):
        assert _foreign_installs(text) == [], text


def test_short_image_names_are_only_for_local_builds():
    text = "FROM mcp-index:minimal as base"
    assert _foreign_names(text) == ["mcp-index:minimal"]
    assert _foreign_names(text, LOCAL_BUILD_IMAGES) == []
    assert _foreign_names("image: example/mcp-index:minimal", LOCAL_BUILD_IMAGES)
