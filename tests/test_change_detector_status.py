"""Git name-status parsing in ChangeDetector (Consiliency/Code-Index-MCP#144)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from mcp_server.indexing.change_detector import ChangeDetector, ChangeInventoryError


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    ).stdout


@pytest.fixture
def detector(tmp_path: Path) -> ChangeDetector:
    return ChangeDetector(tmp_path)


@pytest.mark.parametrize(
    "line, expected",
    [
        ("A\tsrc/a.py", ("src/a.py", "added", None)),
        ("M\tsrc/a.py", ("src/a.py", "modified", None)),
        ("D\tsrc/a.py", ("src/a.py", "deleted", None)),
        ("R095\tsrc/a.py\tsrc/b.py", ("src/b.py", "renamed", "src/a.py")),
        # Type change: the consumer re-derives whether the new entry is indexable.
        ("T\tsrc/a.py", ("src/a.py", "modified", None)),
        # Unmerged (index/worktree diffs only): content must be re-read.
        ("U\tsrc/a.py", ("src/a.py", "modified", None)),
        # Copy: only the destination is new.
        ("C075\tsrc/a.py\tsrc/b.py", ("src/b.py", "added", None)),
    ],
)
def test_status_lines_classify(
    detector: ChangeDetector, line: str, expected: tuple[str, str, str | None]
) -> None:
    change = detector._parse_status_line(line)
    assert change is not None
    assert (change.path, change.change_type, change.old_path) == expected


@pytest.mark.parametrize("line", ["T\tLICENSE", "U\tLICENSE", "C100\tsrc/a.py\tLICENSE"])
def test_unsupported_paths_are_ignored(detector: ChangeDetector, line: str) -> None:
    assert detector._parse_status_line(line) is None


@pytest.mark.parametrize("line", ["X\tsrc/a.py", "B\tsrc/a.py", "Z\tLICENSE", "R100\tsrc/a.py", ""])
def test_unclassifiable_status_refuses_the_inventory(detector: ChangeDetector, line: str) -> None:
    with pytest.raises(ChangeInventoryError):
        detector._parse_status_line(line)


def test_committed_type_changes_are_reported(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "hello.py").write_text("print('hi')\n")
    (repo / "lib.py").write_text("x = 1\n")
    (repo / "link.py").symlink_to("hello.py")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    base = _git(repo, "rev-parse", "HEAD").strip()

    (repo / "lib.py").unlink()
    (repo / "lib.py").symlink_to("hello.py")
    (repo / "link.py").unlink()
    (repo / "link.py").write_text("y = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "swap types")

    changes = ChangeDetector(repo).get_changes_since_commit(base)

    assert sorted((c.path, c.change_type) for c in changes) == [
        ("lib.py", "modified"),
        ("link.py", "modified"),
    ]


@pytest.mark.parametrize(
    "tail",
    [
        b"M\0truncated.py",
        b"M\0",
        b"D\0\0",
        b"\0",
        b"R100\0only.py\0",
        b"C100\0source.py\0\0",
        b"R101\0old.py\0new.py\0",
        b"C\0old.py\0new.py\0",
        b"Mod\0a.py\0",
        b"\xff\0a.py\0",
        b"A\0../escape.py\0",
        b"A\0/absolute.py\0",
    ],
)
def test_bad_record_invalidates_the_whole_inventory(detector: ChangeDetector, tail: bytes) -> None:
    with pytest.raises(ChangeInventoryError):
        detector._parse_status(b"M\0ok.py\0" + tail)


def test_binary_fields_keep_paths_and_record_boundaries(detector: ChangeDetector) -> None:
    data = (
        b"R100\0folder/.gitignore\0no-suffix\0"
        b"C067\0a\tfile.py\0b\nfile.py\0"
        b"R090\0other\0nested/.mcp-index-ignore\0"
        b"M\0 space and \r.py\0"
    )
    assert [(c.path, c.change_type, c.old_path) for c in detector._parse_status(data)] == [
        ("no-suffix", "renamed", "folder/.gitignore"),
        ("b\nfile.py", "added", None),
        ("nested/.mcp-index-ignore", "renamed", "other"),
        (" space and \r.py", "modified", None),
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX Git path bytes")
def test_non_utf8_names_round_trip_in_inventory(detector: ChangeDetector) -> None:
    (change,) = detector._parse_status(b"A\0name-\xff.py\0")
    assert os.fsencode(change.path) == b"name-\xff.py"


def test_real_git_diff_distinguishes_no_changes_and_missing_base(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "café.py").write_text("before = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    detector = ChangeDetector(tmp_path)
    assert detector.get_changes_since_commit("HEAD") == []
    with pytest.raises(subprocess.CalledProcessError):
        detector.get_changes_since_commit("0" * 40)

    (tmp_path / "café.py").write_text("after = 2\n")
    (tmp_path / "nested").mkdir()
    for name in (".gitignore", ".mcp-index-ignore", "nested/.gitignore"):
        (tmp_path / name).write_text("excluded.py\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "policies")
    assert {(c.path, c.change_type) for c in detector.get_changes_since_commit("HEAD^")} == {
        ("café.py", "modified"),
        (".gitignore", "added"),
        (".mcp-index-ignore", "added"),
        ("nested/.gitignore", "added"),
    }


@pytest.mark.skipif(os.name == "nt", reason="POSIX control characters in file names")
def test_staged_unstaged_untracked_and_committed_names(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    old, new = "café\told.py", "new\nname.py"
    (tmp_path / old).write_text("value = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "mv", old, new)
    detector = ChangeDetector(tmp_path)
    (tmp_path / new).write_text("value = 2\n")
    (tmp_path / "\tmore.py").write_text("other = 2\n")
    assert [(c.path, c.change_type, c.old_path) for c in detector.get_uncommitted_changes()] == [
        (new, "renamed", old),
        (new, "modified", None),
        ("\tmore.py", "added", None),
    ]
    _git(tmp_path, "commit", "-qm", "rename")
    (change,) = detector.get_changes_since_commit("HEAD^")
    assert (change.path, change.change_type, change.old_path) == (new, "renamed", old)


def test_real_copy_does_not_remove_or_rename_the_source(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    source = tmp_path / "source.py"
    source.write_text("original = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    (tmp_path / "copy.py").write_bytes(source.read_bytes())
    source.write_text("replacement = 2\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "copy and edit")
    assert "C100" in _git(tmp_path, "diff", "--name-status", "--find-copies", "HEAD^", "HEAD")
    changes = ChangeDetector(tmp_path).get_changes_since_commit("HEAD^")
    assert {(c.path, c.change_type, c.old_path) for c in changes} == {
        ("copy.py", "added", None),
        ("source.py", "modified", None),
    }


def test_oversized_output_refuses_instead_of_parsing_a_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("one = 1\n")
    (tmp_path / "b.py").write_text("two = 2\n")
    _git(tmp_path, "add", ".")
    monkeypatch.setattr("mcp_server.indexing.change_detector._MAX_INVENTORY_BYTES", 7)
    with pytest.raises(ChangeInventoryError, match="input limit"):
        ChangeDetector(tmp_path).get_uncommitted_changes()
