"""Change detection for incremental index updates.

This module provides utilities for detecting file changes between git commits
and determining what needs to be reindexed.
"""

import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, List, Optional, Set

from ..config.env_vars import get_index_git_timeout_seconds
from ..plugins.language_registry import get_all_extensions
from ..utils.subprocess_env import get_full_env
from .admission import BOUNDED_PATH_POLICY

logger = logging.getLogger(__name__)

# Bound the raw status buffer independently of Git's execution deadline.
# Oversized changes are handled by the same committed-tree fallback as failures.
_MAX_INVENTORY_BYTES = 32 * 1024 * 1024
_GitRunner = Callable[..., subprocess.CompletedProcess[bytes]]
_SINGLE_PATH_KINDS = {
    "A": "added",
    "M": "modified",
    "T": "modified",
    "U": "modified",
    "D": "deleted",
}


class ChangeInventoryError(subprocess.SubprocessError):
    """Git reported a change this detector cannot classify.

    It subclasses ``SubprocessError`` so that callers which already treat a
    failed change inventory as "rebuild from the committed tree" (the staged
    sync in ``git_index_manager``) fail closed instead of publishing an
    incremental update that silently omitted the change.
    """


@dataclass
class FileChange:
    """Represents a single file change."""

    path: str
    change_type: str  # "added", "modified", "deleted", "renamed"
    # A Git type change (``T``: regular file <-> symlink <-> gitlink) and an
    # unmerged path (``U``) are reported as "modified": the consumer re-derives
    # whether the new entry is indexable (the staged sync admits only regular
    # committed blobs), so a file that became a symlink or submodule loses its
    # rows and one that became a regular file is indexed.
    old_path: Optional[str] = None  # For renames


def nul_fields(data: bytes) -> Iterator[bytes]:
    """Read nonempty fields, refusing a truncated or malformed Git inventory."""
    start = 0
    while start < len(data):
        end = data.find(b"\0", start)
        if end <= start:
            raise ChangeInventoryError("Empty or unterminated Git inventory field")
        yield data[start:end]
        start = end + 1


def read_git_inventory(args: list[str], cwd: Path, run_git: _GitRunner) -> bytes:
    """Spool Git output so an oversized inventory cannot fill the Python heap."""
    with tempfile.TemporaryFile() as output:
        result = run_git(args, cwd, stdout=output)
        result.check_returncode()
        size = output.seek(0, os.SEEK_END)
        if size > _MAX_INVENTORY_BYTES:
            raise ChangeInventoryError("Git change inventory exceeds the input limit")
        output.seek(0)
        return output.read(size)


def _git_path(field: bytes) -> str:
    path = os.fsdecode(field)
    relative = Path(path)
    if (
        relative.anchor
        or ".." in relative.parts
        or any(part in {"", "."} for part in path.split("/"))
    ):
        raise ChangeInventoryError("Invalid repository-relative Git path")
    return path


class ChangeDetector:
    """Detects file changes between commits for incremental indexing."""

    def __init__(self, repo_path: Path) -> None:
        self.repo_path = repo_path
        self.supported_extensions = get_all_extensions()

    @staticmethod
    def _run_git(
        args: list[str], cwd: Path, *, stdout: BinaryIO
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdout=stdout,
            stderr=subprocess.PIPE,
            check=True,
            timeout=get_index_git_timeout_seconds(),
            env=get_full_env(),
        )

    def get_changes_since_commit(
        self,
        from_commit: str,
        to_commit: str = "HEAD",
        *,
        run_git: _GitRunner | None = None,
    ) -> List[FileChange]:
        """Return a complete inventory or raise so the caller can rebuild safely."""
        # Staged sync supplies its shutdown-aware process-group runner.
        run = run_git or self._run_git
        args = [
            "diff",
            "--name-status",
            "-z",
            "--find-renames",
            "--find-copies",
            "--no-ext-diff",
            "--end-of-options",
            from_commit,
            to_commit,
            "--",
        ]
        return self._parse_status(read_git_inventory(args, self.repo_path, run))

    def get_uncommitted_changes(self) -> List[FileChange]:
        """Read staged, unstaged and untracked names without Git path quoting."""
        changes = []
        for options in (["--cached"], []):
            args = ["diff", *options, "--name-status", "-z", "--find-renames", "--no-ext-diff"]
            changes.extend(
                self._parse_status(read_git_inventory(args, self.repo_path, self._run_git))
            )

        args = ["ls-files", "--others", "--exclude-standard", "-z"]
        for field in nul_fields(read_git_inventory(args, self.repo_path, self._run_git)):
            path = _git_path(field)
            if self._is_supported_file(path):
                changes.append(FileChange(path, "added"))
        return changes

    def _parse_status(self, data: bytes) -> list[FileChange]:
        fields = nul_fields(data)
        changes = []
        for raw in fields:
            try:
                status = raw.decode("ascii")
                paths = [_git_path(next(fields))]
                if status.startswith(("R", "C")):
                    paths.append(_git_path(next(fields)))
            except (StopIteration, UnicodeDecodeError) as exc:
                raise ChangeInventoryError("Malformed Git name-status record") from exc
            change = self._parse_status_line((status, *paths))
            if change:
                changes.append(change)
        return changes

    def _parse_status_line(self, line: tuple[str, ...] | str) -> Optional[FileChange]:
        """Classify one record. Only legacy callers supply a tab-separated string."""
        status, *paths = line.split("\t") if isinstance(line, str) else line
        if status in _SINGLE_PATH_KINDS and len(paths) == 1 and paths[0]:
            if self._is_supported_file(paths[0]):
                return FileChange(paths[0], _SINGLE_PATH_KINDS[status])
            return None
        if re.fullmatch(r"[RC](?:0[0-9]{2}|100)", status) and len(paths) == 2 and all(paths):
            old, new = paths
            if status.startswith("C"):
                # Copying does not change the source.
                return FileChange(new, "added") if self._is_supported_file(new) else None
            if self._is_supported_file(old) or self._is_supported_file(new):
                return FileChange(new, "renamed", old)
            return None
        raise ChangeInventoryError("Unclassifiable Git name-status record")

    def _is_supported_file(self, path: str) -> bool:
        file_path = Path(path)
        return file_path.name in {".gitignore", ".mcp-index-ignore", BOUNDED_PATH_POLICY} or (
            file_path.suffix in self.supported_extensions
        )

    def get_affected_directories(self, changes: List[FileChange]) -> Set[str]:
        """Get set of directories affected by changes.

        Args:
            changes: List of file changes

        Returns:
            Set of directory paths
        """
        directories = set()

        for change in changes:
            dir_path = str(Path(change.path).parent)
            if dir_path != ".":
                directories.add(dir_path)

            # For renames, include old directory too
            if change.old_path:
                old_dir = str(Path(change.old_path).parent)
                if old_dir != ".":
                    directories.add(old_dir)

        return directories

    def estimate_reindex_cost(self, changes: List[FileChange]) -> dict:
        """Estimate the cost of reindexing based on changes.

        Args:
            changes: List of file changes

        Returns:
            Dictionary with cost estimates
        """
        cost = {
            "files_to_index": 0,
            "files_to_remove": 0,
            "files_to_move": 0,
            "estimated_time_seconds": 0.0,
        }

        for change in changes:
            if change.change_type in ["added", "modified"]:
                cost["files_to_index"] += 1
            elif change.change_type == "deleted":
                cost["files_to_remove"] += 1
            elif change.change_type == "renamed":
                cost["files_to_move"] += 1

        # Rough time estimates
        cost["estimated_time_seconds"] = (
            cost["files_to_index"] * 0.1  # 100ms per file to index
            + cost["files_to_remove"] * 0.01  # 10ms per file to remove
            + cost["files_to_move"] * 0.02  # 20ms per file to move
        )

        return cost

    def should_use_incremental(self, changes: List[FileChange], threshold: int = 1000) -> bool:
        """Determine if incremental update is worthwhile.

        Args:
            changes: List of file changes
            threshold: Maximum changes for incremental (default: 1000)

        Returns:
            True if incremental update should be used
        """
        total_changes = len(changes)

        # If too many changes, full reindex might be faster
        if total_changes > threshold:
            logger.info(f"Too many changes ({total_changes}), recommending full reindex")
            return False

        # Check if core directories changed (might affect many files)
        affected_dirs = self.get_affected_directories(changes)
        if any(d in ["src", "lib", "core"] for d in affected_dirs):
            # Major structural changes, might be better to do full reindex
            cost = self.estimate_reindex_cost(changes)
            if cost["files_to_index"] > threshold / 2:
                logger.info("Major structural changes detected, recommending full reindex")
                return False

        return True
