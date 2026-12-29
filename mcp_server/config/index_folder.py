"""Keep a repository's ``.mcp-index`` folder out of Git."""

import logging
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

INDEX_FOLDER_NAME = ".mcp-index"
#: Ignores the whole folder, itself included, so the user's own rules stay untouched.
INDEX_GITIGNORE = "*\n"
UNTRACK_INDEX_COMMAND = f"git rm -r --cached {INDEX_FOLDER_NAME}"
#: Not index data: the index kit puts a README there for people to commit.
_NOT_INDEX_DATA = {f"{INDEX_FOLDER_NAME}/.gitignore", f"{INDEX_FOLDER_NAME}/README.md"}


def _tracked_files(folder: Path | str, pathspec: str) -> set[str]:
    """Return the matching files that Git tracks; none if it cannot say."""
    # Here, because the utils package imports modules that import this one.
    from ..utils.subprocess_env import get_full_env

    try:
        listing = subprocess.run(
            ["git", "ls-files", "-z", "--", pathspec],
            cwd=folder,
            capture_output=True,
            check=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            env=get_full_env(),
        ).stdout
    except OSError, subprocess.SubprocessError:
        return set()
    return set(listing.split("\0")) - {""}


def keep_out_of_git(folder: Path) -> None:
    """Give an existing index folder its own ``.gitignore``, unless it has one.

    Other folders are left alone, and so is a linked one: Git stores only the
    link, and the folder behind it may belong to something else. A file that Git
    tracks but did not check out, as in a sparse checkout, counts as present: Git
    follows its rules, and another one in its place would be a tracked edit.
    """
    if folder.name != INDEX_FOLDER_NAME or folder.is_symlink() or not folder.is_dir():
        return
    path = folder / ".gitignore"
    if path.exists() or _tracked_files(folder, ".gitignore"):
        return
    try:
        with path.open("x", encoding="utf-8") as target:
            target.write(INDEX_GITIGNORE)
    except FileExistsError:
        return
    except OSError as exc:
        logger.warning("Could not write %s (%s)", path, type(exc).__name__)


def tracked_index_message(repo_path: Path | str) -> Optional[str]:
    """Say that Git tracks index files of this repository; None if it does not."""
    count = len(_tracked_files(repo_path, INDEX_FOLDER_NAME) - _NOT_INDEX_DATA)
    if not count:
        return None
    files = "1 file" if count == 1 else f"{count} files"
    return (
        f"Git tracks {files} in the {INDEX_FOLDER_NAME} folder of {repo_path}. "
        "The index holds your source text, and tracked index files can make a sync refuse to run."
    )
