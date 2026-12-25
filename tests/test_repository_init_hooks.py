"""`repository init-hooks` keeps hooks it did not install and finds the folder git uses."""

import fcntl
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner

from mcp_server.cli import repository_commands
from mcp_server.cli.repository_commands import repository

HOOKS = ("post-commit", "pre-push", "post-checkout", "post-merge")
SOURCES = Path(__file__).parent.parent / "mcp-index-kit" / "hooks"
USER_HOOK = "#!/bin/sh\n# runs the MCP Index checks of my team\ngit lfs pre-push\n"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "commit", "-q", "--allow-empty", "-m", "first")
    shutil.rmtree(path / ".git" / "hooks", ignore_errors=True)
    monkeypatch.chdir(path)
    return path


def _init_hooks(*args: str, exit_code: int = 0) -> str:
    result = CliRunner().invoke(repository, ["init-hooks", *args])
    assert result.exit_code == exit_code, result.output
    return result.output


def _user_hook(path: Path, text: str = USER_HOOK) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o750)
    return path


def _assert_installed(hooks: Path) -> None:
    for name in HOOKS:
        assert (hooks / name).read_bytes() == (SOURCES / name).read_bytes()
        assert os.access(hooks / name, os.X_OK)


def test_user_hook_is_backed_up_once_and_restored(repo: Path):
    hooks = repo / ".git" / "hooks"
    target = _user_hook(hooks / "pre-push")

    output = _init_hooks()
    _assert_installed(hooks)
    (backup,) = hooks.glob("pre-push.backup.*")
    assert backup.read_text() == USER_HOOK
    assert backup.name in output

    _init_hooks()
    assert [*hooks.glob("*.backup.*")] == [backup]

    _init_hooks("--disable")
    assert [path.name for path in hooks.iterdir()] == ["pre-push"]
    assert target.read_text() == USER_HOOK
    assert target.stat().st_mode & 0o777 == 0o750


def test_disable_leaves_other_hooks_alone(repo: Path):
    hooks = repo / ".git" / "hooks"
    for name in HOOKS:
        _user_hook(hooks / name)

    _init_hooks("--disable")

    assert {path.name: path.read_text() for path in hooks.iterdir()} == dict.fromkeys(
        HOOKS, USER_HOOK
    )


def test_a_symlinked_user_hook_is_not_written_through(repo: Path):
    script = _user_hook(repo / "scripts" / "pre-push")
    target = repo / ".git" / "hooks" / "pre-push"
    target.parent.mkdir()
    target.symlink_to("../../scripts/pre-push")

    _init_hooks()
    assert script.read_text() == USER_HOOK
    _assert_installed(target.parent)

    _init_hooks("--disable")
    assert os.readlink(target) == "../../scripts/pre-push"
    assert script.read_text() == USER_HOOK


@pytest.mark.parametrize("arguments", [(), ("--disable",)])
def test_an_edited_copy_of_our_hook_is_kept(repo: Path, arguments):
    hooks = repo / ".git" / "hooks"
    _init_hooks()
    edited = (hooks / "pre-push").read_text().replace("exit 0", "make check", 1)
    (hooks / "pre-push").write_text(edited)

    _init_hooks(*arguments)

    (backup,) = hooks.glob("pre-push.backup.*")
    assert backup.read_text() == edited
    # It is not mistaken for a hook of the user's own and put back.
    _init_hooks("--disable")
    assert [path.name for path in hooks.iterdir()] == [backup.name]


def test_linked_worktree_uses_the_shared_hooks_folder(repo: Path, monkeypatch):
    linked = repo.parent / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "other", str(linked))
    monkeypatch.chdir(linked)

    _init_hooks()
    _assert_installed(repo / ".git" / "hooks")
    _init_hooks("--disable")
    assert not [*(repo / ".git" / "hooks").iterdir()]


@pytest.mark.parametrize("folder", [".", "nested"])
def test_core_hooks_path_is_relative_to_the_worktree(repo: Path, monkeypatch, folder):
    _git(repo, "config", "core.hooksPath", ".team-hooks")
    target = _user_hook(repo / ".team-hooks" / "pre-push")
    (repo / "nested").mkdir()
    monkeypatch.chdir(repo / folder)

    _init_hooks()
    _assert_installed(repo / ".team-hooks")
    assert not (repo / ".git" / "hooks").exists()

    _init_hooks("--disable")
    assert target.read_text() == USER_HOOK


def test_submodule_uses_its_own_hooks_folder(repo: Path, monkeypatch, tmp_path: Path):
    library = tmp_path / "library"
    _git(tmp_path, "clone", "-q", str(repo), str(library))
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "sub")
    hooks = repo / ".git" / "modules" / "sub" / "hooks"
    target = _user_hook(hooks / "pre-push")
    monkeypatch.chdir(repo / "sub")

    _init_hooks()
    _assert_installed(hooks)
    assert not (repo / ".git" / "hooks").exists()

    _init_hooks("--disable")
    assert target.read_text() == USER_HOOK


@pytest.mark.parametrize(("arguments", "exit_code"), [((), 0), (("--disable",), 1)])
@pytest.mark.parametrize("layout", ["same_checkout", "other_checkout", "symlink", "renamed"])
def test_hooks_run_from_the_shipped_sources_are_not_touched(
    repo: Path, monkeypatch, layout, arguments, exit_code
):
    """scripts/install-mcp-docker.sh points core.hooksPath at mcp-index-kit/hooks."""
    configured = "renamed" if layout == "renamed" else "mcp-index-kit/hooks"
    shipped = repo / configured
    shutil.copytree(SOURCES, shipped)
    if layout != "other_checkout":
        monkeypatch.setattr(repository_commands, "_HOOK_SOURCES", shipped)
    if layout == "symlink":
        configured = "linked-hooks"
        (repo / configured).symlink_to(shipped)
    _git(repo, "config", "core.hooksPath", configured)
    before = {path.name: path.read_bytes() for path in shipped.iterdir()}

    output = _init_hooks(*arguments, exit_code=exit_code)

    assert "git config --unset core.hooksPath" in output
    assert {path.name: path.read_bytes() for path in shipped.iterdir()} == before


@pytest.mark.parametrize("arguments", [(), ("--disable",)])
@pytest.mark.parametrize("through", ["global_config", "symlink"])
def test_a_hooks_folder_outside_the_repository_is_refused(
    repo: Path, monkeypatch, tmp_path: Path, through, arguments
):
    shared = tmp_path / "shared-hooks"
    _user_hook(shared / "pre-push")
    # One of ours too, which --disable would otherwise remove for every repository.
    shutil.copy2(SOURCES / "post-merge", shared / "post-merge")
    if through == "global_config":
        config = tmp_path / "global.gitconfig"
        config.write_text(f"[core]\n\thooksPath = {shared}\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        named = shared
    else:
        named = repo / ".git" / "hooks"
        named.symlink_to(shared)
    before = {path.name: path.read_bytes() for path in shared.iterdir()}

    output = _init_hooks(*arguments, exit_code=1)

    assert str(named) in output
    assert "Other repositories may use it" in output
    assert {path.name: path.read_bytes() for path in shared.iterdir()} == before


def test_the_command_to_unset_a_global_hooks_path_is_named(repo: Path, monkeypatch, tmp_path: Path):
    shipped = tmp_path / "checkout" / "mcp-index-kit" / "hooks"
    shutil.copytree(SOURCES, shipped)
    config = tmp_path / "global.gitconfig"
    config.write_text(f"[core]\n\thooksPath = {shipped}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))

    output = _init_hooks("--disable", exit_code=1)

    assert "`git config --global --unset core.hooksPath`" in output
    # The command does what the message says.
    _git(repo, "config", "--global", "--unset", "core.hooksPath")
    _init_hooks()
    _assert_installed(repo / ".git" / "hooks")


@pytest.mark.parametrize("arguments", [(), ("--disable",)])
def test_an_empty_core_hooks_path_is_refused(repo: Path, arguments):
    _git(repo, "config", "core.hooksPath", "")

    output = _init_hooks(*arguments, exit_code=1)

    assert "`git config --unset core.hooksPath`" in output
    assert [path.name for path in repo.iterdir()] == [".git"]


def test_a_backup_made_by_another_run_is_never_replaced(repo: Path, monkeypatch):
    """Another installer backs up the user's hook just before this run moves it."""
    hooks = repo / ".git" / "hooks"
    target = _user_hook(hooks / "pre-push")
    moved = []

    def with_rival(move):
        def run(self, destination):
            if self == target and not moved:
                moved.append(destination)
                # The rival wants the same name and takes another one if it is claimed.
                rival = Path(destination)
                if os.path.lexists(rival):
                    rival = rival.with_name(f"{rival.name}_7")
                os.rename(target, rival)
                shutil.copy2(SOURCES / "pre-push", target)
            return move(self, destination)

        return run

    monkeypatch.setattr(Path, "rename", with_rival(Path.rename))
    monkeypatch.setattr(Path, "replace", with_rival(Path.replace))

    _init_hooks()

    assert moved
    assert USER_HOOK in [path.read_text() for path in hooks.glob("pre-push.backup.*")]
    _init_hooks("--disable")
    assert target.read_text() == USER_HOOK


@pytest.mark.parametrize("moved", [True, False])
def test_a_failed_move_never_deletes_the_hook(repo: Path, monkeypatch, moved):
    """The move can report an error although it happened, such as a lost NFS reply."""
    hooks = repo / ".git" / "hooks"
    target = _user_hook(hooks / "pre-push")
    replace = os.replace

    def failing(source, destination, **kwargs):
        if Path(source) != target:
            return replace(source, destination, **kwargs)
        if moved:
            replace(source, destination, **kwargs)
        raise OSError("no reply")

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", failing)
        assert "no reply" in _init_hooks(exit_code=1)

    (backup,) = hooks.glob("pre-push.backup.*")
    assert (backup if moved else target).read_text() == USER_HOOK
    output = _init_hooks("--disable")
    assert (backup.name in output) is moved

    # A name that was only claimed is never restored as the user's hook.
    if not moved:
        target.unlink()
        assert backup.name not in _init_hooks("--disable")


def test_a_run_waits_for_another_run_on_the_same_folder(repo: Path):
    hooks = repo / ".git" / "hooks"
    target = _user_hook(hooks / "pre-push")
    holder = os.open(hooks, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    run = threading.Thread(target=_init_hooks)
    try:
        run.start()
        run.join(timeout=1)
        assert run.is_alive()
        assert [path.name for path in hooks.iterdir()] == ["pre-push"]
        assert target.read_text() == USER_HOOK
    finally:
        os.close(holder)
        run.join(timeout=30)
    assert not run.is_alive()
    _assert_installed(hooks)


def test_disable_names_a_backup_left_without_our_hook(repo: Path):
    hooks = repo / ".git" / "hooks"
    _user_hook(hooks / "pre-push")
    _init_hooks()
    (hooks / "pre-push").unlink()

    output = _init_hooks("--disable")

    (backup,) = hooks.iterdir()
    assert backup.read_text() == USER_HOOK
    assert backup.name in output


def test_the_newest_backup_is_chosen_by_number(repo: Path):
    hooks = repo / ".git" / "hooks"
    _init_hooks()
    for suffix in ("20260101_000000", "20260101_000000_2", "20260101_000000_10"):
        _user_hook(hooks / f"pre-push.backup.{suffix}", f"#!/bin/sh\n# {suffix}\n")

    _init_hooks("--disable")

    assert "20260101_000000_10" in (hooks / "pre-push").read_text()


def test_missing_hook_files_fail_without_a_change(repo: Path, monkeypatch, tmp_path: Path):
    target = _user_hook(repo / ".git" / "hooks" / "pre-push")
    monkeypatch.setattr(repository_commands, "_HOOK_SOURCES", tmp_path / "absent", raising=False)
    monkeypatch.setattr(
        repository_commands, "__file__", str(tmp_path / "a" / "b" / "repository_commands.py")
    )

    output = _init_hooks(exit_code=1)

    assert "Git hooks installed" not in output
    assert [path.name for path in target.parent.iterdir()] == ["pre-push"]
    assert target.read_text() == USER_HOOK


def test_outside_a_repository_fails(repo: Path, monkeypatch, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    assert "Not in a git repository" in _init_hooks(exit_code=1)
    assert not [*outside.iterdir()]
