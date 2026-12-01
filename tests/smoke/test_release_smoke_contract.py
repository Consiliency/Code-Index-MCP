"""P22 release smoke contract tests."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
GHCR_IMAGE = "ghcr.io/consiliency/code-index-mcp"
LEGACY_IMAGE_NAMESPACE = "viperjuice/code-index-mcp"
HELPER_PATHS = (
    "scripts/install-mcp-docker.sh",
    "scripts/install-mcp-docker.ps1",
    "scripts/setup-mcp-json.sh",
    "scripts/setup-mcp-json.ps1",
    "scripts/build-images.sh",
)
# Static doc/helper surfaces name the current owner-namespaced image directly.
STATIC_IMAGE_SURFACES = (
    "README.md",
    "docker/README.md",
    *HELPER_PATHS,
)
# Every workflow must be free of a hardcoded image namespace.
WORKFLOW_SURFACES = (
    ".github/workflows/ci-cd-pipeline.yml",
    ".github/workflows/release-automation.yml",
    ".github/workflows/container-registry.yml",
)
# Workflows that build, push, or sign the image must derive the namespace from
# the repository owner at runtime so an ownership transfer follows automatically.
OWNER_DERIVED_WORKFLOWS = (
    ".github/workflows/container-registry.yml",
    ".github/workflows/release-automation.yml",
)

# Every job that builds/pushes/signs an image must carry its OWN owner-derivation
# step (GITHUB_ENV is job-scoped), so assert the derive-step count per workflow —
# a file-level "present at least once" check would still pass if only one of the
# container jobs derived while the others silently resolved an empty namespace.
OWNER_DERIVED_STEP_COUNTS = {
    ".github/workflows/container-registry.yml": 3,  # alpha-build, push-manifests, sign
    ".github/workflows/release-automation.yml": 2,  # build-release, verify-container
}
_DERIVE_STEP = 'owner="${GITHUB_REPOSITORY_OWNER,,}"'


def _read(relative_path: str) -> str:
    return (REPO / relative_path).read_text(encoding="utf-8")


def test_release_smoke_entrypoints_exist():
    script = REPO / "scripts/release_smoke.py"
    assert script.exists(), "scripts/release_smoke.py is required"
    text = script.read_text(encoding="utf-8") + _read("scripts/installed_runtime_smoke.py")
    for mode in ("--wheel", "--stdio", "--container", "--all"):
        assert mode in text
    for contract in ("get_status", "index_unavailable", "safe_fallback", "native_search"):
        assert contract in text
    assert "unregistered_repository" in text
    for entrypoint in ('"mcp-index"', '"index-it-mcp"'):
        assert entrypoint in text
    assert '"code-index-mcp"' in text
    assert "boot_test_server" not in text
    assert "sys.path.insert" not in text
    assert "ClientSession" in text
    assert "site-packages" in text
    assert 'docker", "restart' in text

    makefile = _read("Makefile")
    assert re.search(r"^release-smoke:", makefile, re.MULTILINE)
    assert re.search(r"^release-smoke-container:", makefile, re.MULTILINE)
    assert "scripts/release_smoke.py --wheel --stdio --unconstrained" in makefile
    assert "scripts/release_smoke.py --container" in makefile


def test_delivered_wheel_never_builds_and_checks_registry_digest(tmp_path, monkeypatch):
    from scripts import release_smoke as smoke

    wheel = tmp_path / "index_it_mcp-1.4.1-py3-none-any.whl"
    wheel.write_bytes(b"registry fixture")
    calls = []
    monkeypatch.setattr(smoke, "_run", lambda command, **kwargs: calls.append(command))
    monkeypatch.setattr(smoke, "validate_wheel_source", lambda *args: {"version": "1.4.1"})

    def reached_install(_):
        raise RuntimeError("reached install without build")

    monkeypatch.setattr(
        smoke.venv, "EnvBuilder", lambda **kwargs: SimpleNamespace(create=reached_install)
    )
    with pytest.raises(ValueError, match="digest mismatch"):
        smoke.smoke_wheel(wheel, "0" * 64)
    assert calls == []
    with pytest.raises(RuntimeError, match="reached install"):
        smoke.smoke_wheel(wheel, hashlib.sha256(wheel.read_bytes()).hexdigest())
    assert calls and all(command[:2] != ["uv", "build"] for command in calls)


def _fake_unconstrained_tools(monkeypatch, smoke, *, version="1.6.0", mcp="2.3.0"):
    calls = []
    monkeypatch.setattr(smoke, "validate_wheel_source", lambda *args: {"version": version})

    def run(command, **kwargs):
        calls.append((command, kwargs.get("env")))

    def output(command, **kwargs):
        calls.append((command, kwargs.get("env")))
        if command[-1] == "--version":
            return f"code-index-mcp, version {version}\n"
        return f"index-it-mcp @ file:///dist/x.whl\nmcp=={mcp}\nopenai==3.46.0\n"

    monkeypatch.setattr(smoke, "_run", run)
    monkeypatch.setattr(smoke, "_output", output)
    return calls


def test_unconstrained_smoke_installs_the_wheel_alone_and_starts_stdio(tmp_path, monkeypatch):
    """1.5.0/1.4.1 shipped mcp>=1.0.0: only an install without the lock sees mcp 2.x."""
    from scripts import release_smoke as smoke

    wheel = tmp_path / "index_it_mcp-1.6.0-py3-none-any.whl"
    wheel.write_bytes(b"registry fixture")
    cache = tmp_path / "grammar-cache"
    monkeypatch.setenv("TREE_SITTER_LANGUAGE_PACK_CACHE_DIR", str(cache))
    monkeypatch.setenv("TREE_SITTER_LANGUAGE_PACK_LIBS_DIR", str(tmp_path / "locked-libs"))
    monkeypatch.setenv("UV_CONSTRAINT", str(tmp_path / "requirements.txt"))
    monkeypatch.setenv("PIP_CONSTRAINT", str(tmp_path / "requirements.txt"))
    # Settings --no-config does not block, which could resolve older versions
    # than a PyPI user gets (#125 review S2).
    for key, value in {
        "UV_OFFLINE": "1",
        "UV_DEFAULT_INDEX": "https://mirror.invalid/simple",
        "UV_INDEX_URL": "https://mirror.invalid/simple",
        "UV_FIND_LINKS": str(tmp_path / "links"),
        "UV_EXCLUDE": "mcp",
        "UV_EXCLUDE_NEWER": "2026-01-01",
    }.items():
        monkeypatch.setenv(key, value)
    calls = _fake_unconstrained_tools(monkeypatch, smoke)

    resolved = smoke.smoke_wheel_unconstrained(
        wheel, hashlib.sha256(b"registry fixture").hexdigest()
    )

    commands = [command for command, _ in calls]
    assert resolved["mcp"] == "2.3.0" and resolved["openai"] == "3.46.0"
    assert not any(command[:2] in (["uv", "build"], ["uv", "export"]) for command in commands)
    venv_command = next(command for command in commands if command[:2] == ["uv", "venv"])
    assert venv_command[venv_command.index("--python") + 1] == "3.14"
    install, install_env = next(
        (command, env) for command, env in calls if command[:3] == ["uv", "pip", "install"]
    )
    assert "--no-config" in install and install[-1].endswith(wheel.name)
    assert not {"-c", "--constraint", "-r", "--requirement", "--override"} & set(install)
    assert install[install.index("--default-index") + 1] == "https://pypi.org/simple"
    assert set(install_env) <= set(smoke._UNCONSTRAINED_ENV_ALLOW)
    assert not any(
        key.startswith(("UV_", "PIP_"))
        and key
        not in (
            "UV_CACHE_DIR",
            "UV_PYTHON_INSTALL_DIR",
        )
        for key in install_env
    )
    assert ["uv", "pip", "check"] == commands[commands.index(install) + 1][:3]
    version = next(command for command in commands if command[-1] == "--version")
    assert version[0].endswith("index-it-mcp")
    prefetch, prefetch_env = next(
        (command, env) for command, env in calls if command[1:3] == ["grammars", "prefetch"]
    )
    assert prefetch[-2:] == ["--cache-dir", str(cache)]
    assert prefetch_env["TREE_SITTER_LANGUAGE_PACK_CACHE_DIR"] == str(cache)
    assert "TREE_SITTER_LANGUAGE_PACK_LIBS_DIR" not in prefetch_env
    modes = [command[-1] for command in commands if "--mode" in command]
    assert modes == ["prepare", "initialize", "stdio"]
    first_probe = next(command for command in commands if "--mode" in command)
    assert commands.index(version) < commands.index(prefetch) < commands.index(first_probe)
    probe_env = next(env for command, env in calls if "--mode" in command)
    assert probe_env["TREE_SITTER_LANGUAGE_PACK_CACHE_DIR"] == str(cache)
    assert probe_env["HOME"] != os.environ.get("HOME")


def test_unconstrained_smoke_uses_a_private_grammar_cache_by_default(tmp_path, monkeypatch):
    from scripts import release_smoke as smoke

    wheel = tmp_path / "index_it_mcp-1.6.0-py3-none-any.whl"
    wheel.write_bytes(b"registry fixture")
    monkeypatch.delenv("TREE_SITTER_LANGUAGE_PACK_CACHE_DIR", raising=False)
    calls = _fake_unconstrained_tools(monkeypatch, smoke)
    smoke.smoke_wheel_unconstrained(wheel, hashlib.sha256(b"registry fixture").hexdigest())
    prefetch = next(command for command, _ in calls if command[1:3] == ["grammars", "prefetch"])
    assert prefetch[-1].startswith(tempfile.gettempdir()) and prefetch[-1].endswith("grammar-cache")


def test_unconstrained_smoke_refuses_a_wheel_reporting_another_version(tmp_path, monkeypatch):
    from scripts import release_smoke as smoke

    wheel = tmp_path / "index_it_mcp-1.6.0-py3-none-any.whl"
    wheel.write_bytes(b"registry fixture")
    calls = _fake_unconstrained_tools(monkeypatch, smoke, version="1.4.1")
    with pytest.raises(RuntimeError, match="--version differs"):
        smoke.smoke_wheel_unconstrained(wheel, hashlib.sha256(b"registry fixture").hexdigest())
    assert not any("--mode" in command for command, _ in calls)
    with pytest.raises(ValueError, match="registry SHA256"):
        smoke.smoke_wheel_unconstrained(wheel)


def test_release_smoke_cli_builds_once_for_locked_and_unconstrained(tmp_path, monkeypatch):
    from scripts import release_smoke as smoke

    built = tmp_path / "index_it_mcp-1.6.0-py3-none-any.whl"
    seen = []
    monkeypatch.setattr(
        smoke, "build_wheel", lambda dist: (seen.append("build"), (built, "a" * 64))[1]
    )
    monkeypatch.setattr(smoke, "smoke_wheel", lambda *args: seen.append(("locked", args)))
    monkeypatch.setattr(
        smoke,
        "smoke_wheel_unconstrained",
        lambda *args, **kwargs: seen.append(("unconstrained", args, kwargs)),
    )
    monkeypatch.setattr(smoke.sys, "argv", ["smoke", "--wheel", "--stdio", "--unconstrained"])
    smoke.main()
    assert seen == [
        "build",
        ("locked", (built, "a" * 64)),
        ("unconstrained", (built, "a" * 64), {"python": "3.14"}),
    ]

    monkeypatch.setattr(
        smoke.sys,
        "argv",
        ["smoke", "--unconstrained", "--image-ref", GHCR_IMAGE + "@sha256:" + "a" * 64],
    )
    with pytest.raises(SystemExit, match="cannot mix"):
        smoke.main()


def _fake_stdio_server(tmp_path, body):
    server = tmp_path / "fake-index-it-mcp"
    server.write_text(f"#!{sys.executable}\nimport json, sys\n{body}\n")
    server.chmod(0o755)
    return str(server)


@pytest.mark.parametrize("reported", ["9.9.9", "2.3.0"])
def test_initialize_probe_speaks_raw_json_rpc_without_an_mcp_client(tmp_path, capsys, reported):
    """serverInfo.version must be the package version, not mcp's (#128)."""
    probe = _load_runtime_probe()
    tools = [{"name": name} for name in sorted(probe.REQUIRED_TOOLS)]
    server = _fake_stdio_server(
        tmp_path,
        f"""
assert sys.argv[1:] == ["stdio"]
for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "initialize":
        result = {{"protocolVersion": message["params"]["protocolVersion"],
                   "serverInfo": {{"name": "fake", "version": {reported!r}}},
                   "capabilities": {{}}}}
    elif message.get("method") == "tools/list":
        print(json.dumps({{"jsonrpc": "2.0", "method": "notifications/message"}}), flush=True)
        result = {{"tools": {tools!r}}}
    else:
        continue
    print(json.dumps({{"jsonrpc": "2.0", "id": message["id"], "result": result}}), flush=True)
""",
    )
    if reported == "2.3.0":  # the mcp library version, as before #128
        with pytest.raises(AssertionError, match="serverInfo.version is '2.3.0'"):
            probe.initialize_probe(tmp_path, server, timeout=20, expected_version="9.9.9")
        return
    probe.initialize_probe(tmp_path, server, timeout=20, expected_version="9.9.9")
    output = capsys.readouterr().out
    assert '"stdio_initialize": "passed"' in output
    assert '"server_version": "9.9.9"' in output


def test_initialize_probe_fails_fast_when_the_server_cannot_import(tmp_path, capsys):
    probe = _load_runtime_probe()
    server = _fake_stdio_server(
        tmp_path,
        "sys.stderr.write(\"ImportError: cannot import name 'McpError'\\n\"); sys.exit(1)",
    )
    with pytest.raises(RuntimeError, match="exited before response 1"):
        probe.initialize_probe(tmp_path, server, timeout=20)
    assert "McpError" in capsys.readouterr().err


@pytest.fixture(scope="module")
def reviewed_wheel(tmp_path_factory):
    root = tmp_path_factory.mktemp("reviewed-wheel")
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(root)],
        cwd=REPO,
        check=True,
        capture_output=True,
        timeout=180,
    )
    return next(root.glob("*.whl"))


@pytest.mark.parametrize(
    "damage", [None, "name", "version", "dependency", "entrypoint", "code", "missing", "extra"]
)
def test_wheel_source_binding(reviewed_wheel, tmp_path, damage):
    from scripts import release_smoke as smoke

    with zipfile.ZipFile(reviewed_wheel) as archive:
        content = {name: archive.read(name) for name in archive.namelist()}
    metadata = next(name for name in content if name.endswith(".dist-info/METADATA"))
    entrypoints = next(name for name in content if name.endswith(".dist-info/entry_points.txt"))
    if damage == "name":
        content[metadata] = content[metadata].replace(b"Name: index-it-mcp", b"Name: other-package")
    elif damage == "version":
        content[metadata] = content[metadata].replace(b"Version: 1.6.0", b"Version: 1.5.1")
    elif damage == "dependency":
        content[metadata] = content[metadata].replace(b"Requires-Dist: mcp<2.4,>=2.2\n", b"")
    elif damage == "entrypoint":
        content[entrypoints] = content[entrypoints].replace(
            b"mcp_server.cli:cli", b"mcp_server.old:cli"
        )
    elif damage == "code":
        content["mcp_server/__init__.py"] += b"\n# unrelated build\n"
    elif damage == "missing":
        del content["mcp_server/__init__.py"]
    elif damage == "extra":
        content["injected.pth"] = b"import injected\n"
    wheel = tmp_path / reviewed_wheel.name
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in content.items():
            archive.writestr(name, data)
    if damage:
        with pytest.raises(ValueError, match="differs|differ"):
            smoke.validate_wheel_source(wheel)
    else:
        result = smoke.validate_wheel_source(wheel)
        assert result["version"] == "1.6.0"
        assert result["source_files_verified"] > 290


def test_container_smoke_first_indexes_typescript_offline_as_the_image_user(monkeypatch):
    """The cold-image proof: after ``prepare`` and before any other index, the
    image's own (non-root) USER indexes a TypeScript file with no network, so the
    grammars can only come from the build-time prewarm and export."""
    from scripts import release_smoke as smoke

    calls = []
    monkeypatch.setattr(smoke.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(smoke, "_run", lambda command, **kwargs: calls.append(command))

    def output(command, **kwargs):
        if command[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(command, 1)
        return "sha256:" + "a" * 64

    monkeypatch.setattr(smoke.subprocess, "check_output", output)
    monkeypatch.setattr(smoke.subprocess, "run", lambda command, **kwargs: None)
    with pytest.raises(subprocess.TimeoutExpired):
        smoke.smoke_container()

    probes = [command for command in calls if "--mode" in command]
    modes = [command[command.index("--mode") + 1] for command in probes]
    assert modes == ["schema", "prepare", "typescript", "python"]
    offline = probes[2]
    assert offline[:5] == ["docker", "run", "--rm", "--network", "none"]
    assert offline[-1] == "--offline"
    # No uid override: the image's configured USER runs it.
    assert not {"--user", "-u"} & set(offline)
    assert all("--network" not in command for command in probes[:2] + probes[3:])

    probe = _read("scripts/installed_runtime_smoke.py")
    assert 'assert interfaces == ["lo"]' in probe
    assert "os.getuid() != 0" in probe


def test_ambiguous_smoke_container_creation_cleans_owned_name(monkeypatch):
    from scripts import release_smoke as smoke

    calls = []
    monkeypatch.setattr(smoke.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(smoke, "_run", lambda command, **kwargs: calls.append(command))

    def output(command, **kwargs):
        if command[:2] == ["docker", "run"]:
            calls.append(command)
            raise subprocess.TimeoutExpired(command, 1)
        return "sha256:" + "a" * 64

    monkeypatch.setattr(smoke.subprocess, "check_output", output)
    monkeypatch.setattr(smoke.subprocess, "run", lambda command, **kwargs: calls.append(command))
    with pytest.raises(subprocess.TimeoutExpired):
        smoke.smoke_container()
    assert calls[0][:3] == ["docker", "build", "-f"]
    launch = next(command for command in calls if "--name" in command)
    name = launch[launch.index("--name") + 1]
    assert name.startswith("mcp-release-smoke-")
    assert calls[-1] == ["docker", "rm", "-f", name]


@pytest.mark.parametrize("damage", [None, "version", "revision", "missing", "signature"])
def test_delivered_image_never_builds_and_requires_immutable_reference(
    tmp_path, monkeypatch, damage
):
    from scripts import release_smoke as smoke

    image = GHCR_IMAGE + "@sha256:" + "a" * 64
    calls = []
    monkeypatch.setattr(smoke.shutil, "which", lambda _: "/usr/bin/docker")
    source = "c" * 40
    labels = {
        "org.opencontainers.image.version": "v1.6.0",
        "org.opencontainers.image.revision": source,
    }
    if damage in {"version", "revision"}:
        labels["org.opencontainers.image." + damage] = "wrong"
    elif damage == "missing":
        labels = None

    def output(command, **kwargs):
        if command[0] == "git":
            return source
        if "{{json .RepoDigests}}" in command:
            return json.dumps([image])
        if "{{json .Config.Labels}}" in command:
            return json.dumps(labels)
        return "sha256:" + "b" * 64

    monkeypatch.setattr(smoke.subprocess, "check_output", output)

    def run(command, **kwargs):
        calls.append(command)
        if command[0] == "cosign" and damage == "signature":
            raise subprocess.CalledProcessError(1, command)
        if command[:2] == ["docker", "run"]:
            raise RuntimeError("reached delivered runtime")

    monkeypatch.setattr(smoke, "_run", run)
    with pytest.raises(ValueError, match="immutable"):
        smoke.smoke_container(GHCR_IMAGE + ":latest")
    assert not calls
    if damage in {"version", "revision", "missing"}:
        with pytest.raises(ValueError, match="labels differ"):
            smoke.smoke_container(image)
        assert calls == [["docker", "pull", image]]
    elif damage == "signature":
        with pytest.raises(subprocess.CalledProcessError):
            smoke.smoke_container(image)
        assert not any(command[:2] == ["docker", "run"] for command in calls)
    else:
        with pytest.raises(RuntimeError, match="delivered runtime"):
            smoke.smoke_container(image)
    if damage not in {"version", "revision", "missing"}:
        signature = next(command for command in calls if command[0] == "cosign")
        assert signature[-2:] == ["--certificate-github-workflow-sha", source]
    assert calls[0] == ["docker", "pull", image]
    assert all(command[:2] != ["docker", "build"] for command in calls)


def test_delivered_smoke_cli_cannot_fall_back_to_partial_build(monkeypatch):
    from scripts import release_smoke as smoke

    monkeypatch.setattr(
        smoke.sys, "argv", ["smoke", "--all", "--image-ref", GHCR_IMAGE + "@sha256:" + "a" * 64]
    )
    with pytest.raises(SystemExit, match="cannot mix"):
        smoke.main()


def test_delivered_image_accepts_explicit_recovery_signer_commit(monkeypatch):
    from scripts import release_smoke as smoke

    image = GHCR_IMAGE + "@sha256:" + "a" * 64
    source, signer = "c" * 40, "d" * 40
    calls = []
    monkeypatch.setattr(smoke.shutil, "which", lambda _: "/usr/bin/cosign")

    def output(command, **kwargs):
        if command[:2] == ["git", "rev-parse"]:
            return source
        if "{{json .RepoDigests}}" in command:
            return json.dumps([image])
        if "{{json .Config.Labels}}" in command:
            return json.dumps(
                {
                    "org.opencontainers.image.version": "v1.6.0",
                    "org.opencontainers.image.revision": source,
                }
            )
        return "sha256:" + "b" * 64

    monkeypatch.setattr(smoke.subprocess, "check_output", output)

    def run(command, **kwargs):
        calls.append(command)
        if command[:2] == ["docker", "run"]:
            raise RuntimeError("reached delivered runtime")

    monkeypatch.setattr(smoke, "_run", run)
    with pytest.raises(RuntimeError, match="reached delivered runtime"):
        smoke.smoke_container(image, image_signer_sha=signer)
    assert ["git", "merge-base", "--is-ancestor", source, signer] in calls
    assert ["git", "merge-base", "--is-ancestor", signer, "origin/main"] in calls
    signature = next(command for command in calls if command[0] == "cosign")
    assert signature[-2:] == ["--certificate-github-workflow-sha", signer]
    assert (
        "https://github.com/Consiliency/Code-Index-MCP/.github/workflows/"
        "sign-published-image.yml@refs/heads/main"
    ) in signature


def test_pyproject_has_console_script_and_build_dependency():
    with (REPO / "pyproject.toml").open("rb") as f:
        data = tomllib.load(f)

    scripts = data["project"]["scripts"]
    assert scripts["mcp-index"] == "mcp_server.cli:cli"
    assert scripts["index-it-mcp"] == "mcp_server.cli:cli"
    assert "code-index-mcp" not in scripts

    dev_deps = data["project"]["optional-dependencies"]["dev"]
    assert any(dep.startswith("build>=") for dep in dev_deps)
    assert "storage/migrations/*.sql" in data["tool"]["setuptools"]["package-data"]["mcp_server"]


def test_workflows_reuse_shared_release_smoke_commands():
    workflows = {
        path.name: path.read_text(encoding="utf-8")
        for path in (REPO / ".github/workflows").glob("*.yml")
    }

    assert "make agent-gate" in workflows["ci-cd-pipeline.yml"]
    assert "make release-smoke" in workflows["release-automation.yml"]
    assert "make release-smoke-container" in workflows["container-registry.yml"]
    assert "pip install build wheel" not in workflows["release-automation.yml"]


def test_alpha_docs_truth_and_release_preflight_cover_p34_and_container_smoke():
    makefile = _read("Makefile")
    release_automation = _read(".github/workflows/release-automation.yml")

    alpha_docs_truth = makefile.split("alpha-docs-truth:", 1)[1].split(
        "alpha-production-matrix:", 1
    )[0]
    assert "tests/docs/test_p34_public_alpha_recut.py" in alpha_docs_truth

    publish_preflight = release_automation.split("preflight-publish:", 1)[1].split(
        "build-release:", 1
    )[0]
    assert "make agent-gate" in publish_preflight
    assert "make release-smoke" in publish_preflight
    assert "make release-smoke-container" in publish_preflight
    assert publish_preflight.index("make agent-gate") < publish_preflight.index(
        "make release-smoke"
    )
    assert publish_preflight.index("make release-smoke") < publish_preflight.index(
        "make release-smoke-container"
    )


def test_ghcr_image_namespace_is_owner_derived_across_release_surfaces():
    stale_patterns = (
        "ghcr.io/code-index-mcp/mcp-index",
        "IMAGE_NAME: ${{ github.repository }}",
        "DOCKER_IMAGE_NAME: ${{ github.repository }}",
    )
    offenders: dict[str, list[str]] = {}

    def note(path: str, problem: str) -> None:
        offenders.setdefault(path, []).append(problem)

    # No surface may carry the frozen legacy namespace or a stale image variant.
    for relative_path in (*STATIC_IMAGE_SURFACES, *WORKFLOW_SURFACES):
        text = _read(relative_path)
        for pattern in stale_patterns:
            if pattern in text:
                note(relative_path, f"stale pattern {pattern}")
        if LEGACY_IMAGE_NAMESPACE in text:
            note(relative_path, f"legacy namespace {LEGACY_IMAGE_NAMESPACE}")

    # Docs must name the current owner-namespaced image directly.
    for relative_path in ("README.md", "docker/README.md"):
        if GHCR_IMAGE not in _read(relative_path):
            note(relative_path, f"missing {GHCR_IMAGE}")

    # Workflows must not hardcode the current namespace either -- they derive it.
    for relative_path in WORKFLOW_SURFACES:
        if GHCR_IMAGE in _read(relative_path):
            note(relative_path, "hardcoded current namespace; expected owner derivation")

    # Build/push/sign workflows must derive the namespace from the repo owner --
    # once per image-consuming job, not merely once per file.
    for relative_path in OWNER_DERIVED_WORKFLOWS:
        text = _read(relative_path)
        derive_count = text.count(_DERIVE_STEP)
        expected = OWNER_DERIVED_STEP_COUNTS.get(relative_path)
        if expected is not None:
            if derive_count != expected:
                note(
                    relative_path,
                    f"expected {expected} owner-derivation steps "
                    f"(one per image-consuming job), found {derive_count}",
                )
        elif derive_count == 0:
            note(relative_path, "missing owner-derivation step")
        if "${{ env.IMAGE_REF }}" not in text:
            note(relative_path, "image tags not derived from env.IMAGE_REF")

    assert offenders == {}


def test_docs_and_helpers_do_not_reference_retired_image_variants():
    stale = {}
    for relative_path in ("README.md", "docker/README.md", *HELPER_PATHS):
        text = _read(relative_path)
        hits = re.findall(r"mcp-index:(?:minimal|standard)", text)
        if hits:
            stale[relative_path] = hits

    assert stale == {}


def _load_runtime_probe():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "installed_runtime_smoke_under_test", REPO / "scripts" / "installed_runtime_smoke.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_smoke_sweeps_keep_the_grammar_cache_private_then_remove_it(tmp_path):
    """#116 review N3: both smokes sweep the synthetic root the same way."""
    import os
    import stat

    probe = _load_runtime_probe()
    root = tmp_path / "runtime"
    cache = root / "home" / ".cache" / "tree-sitter-language-pack" / "v1" / "libs"
    cache.mkdir(parents=True)
    pack = root / "home" / ".cache" / "tree-sitter-language-pack"
    for directory in (pack, pack / "v1", cache):
        os.chmod(directory, 0o700)
    (root / "indexes").mkdir()
    outside = tmp_path / "caller-cache" / "tree-sitter-language-pack"
    outside.mkdir(parents=True)
    (root / "linked").symlink_to(tmp_path / "caller-cache")

    probe.release_synthetic_root(root)
    assert stat.S_IMODE(os.stat(root / "indexes").st_mode) == 0o777
    assert stat.S_IMODE(os.stat(root / "home" / ".cache").st_mode) == 0o777
    for directory in (pack, pack / "v1", cache):
        assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700

    probe.release_synthetic_root(root, final=True)
    assert not pack.exists()
    assert outside.is_dir(), "a cache outside the synthetic root must survive"
    assert stat.S_IMODE(os.stat(root / "indexes").st_mode) == 0o777

    safety = (REPO / "scripts" / "safety_runtime_smoke.py").read_text(encoding="utf-8")
    assert "probe.release_synthetic_root(args.root, final=True)" in safety
    assert ".chmod(0o777)" not in safety
