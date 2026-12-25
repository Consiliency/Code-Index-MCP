"""The repository's own ``.mcp-index.json`` switch for indexing."""

import json
import logging
import threading
from pathlib import Path
from typing import Set

logger = logging.getLogger(__name__)

INDEX_CONFIG_NAME = ".mcp-index.json"
#: ``IndexSyncResult.code`` of a refusal caused by the setting.
INDEXING_DISABLED = "indexing_disabled"

_announced: Set[str] = set()
_announced_lock = threading.Lock()


def indexing_disabled(repo_path: Path | str) -> bool:
    """Whether the repository sets the top-level ``enabled`` to JSON ``false``.

    Only that exact value counts. A missing, unreadable or malformed file, any
    other value, and a nested ``enabled`` (semantic search and GitHub artifacts
    have their own) leave indexing on.
    """
    config = Path(repo_path) / INDEX_CONFIG_NAME
    try:
        # Not a pipe or device: opening one could block a watcher thread.
        if not config.is_file():
            return False
        # jq skips a byte order mark, so the hooks and this check agree.
        content = json.loads(config.read_text(encoding="utf-8-sig"))
    except OSError, ValueError, RecursionError:
        return False
    return isinstance(content, dict) and content.get("enabled") is False


def indexing_disabled_message(repo_path: Path | str) -> str:
    return (
        f'Indexing is disabled by "enabled": false in {Path(repo_path) / INDEX_CONFIG_NAME}. '
        "Set it to true to index this repository; an existing index is kept."
    )


def skip_disabled_repository(repo_path: Path | str) -> bool:
    """``indexing_disabled`` for automatic work, logged once until it is enabled again."""
    key = str(repo_path)
    disabled = indexing_disabled(repo_path)
    with _announced_lock:
        announce = disabled and key not in _announced
        if disabled:
            _announced.add(key)
        else:
            _announced.discard(key)
    if announce:
        logger.warning("Skipping automatic work. %s", indexing_disabled_message(repo_path))
    return disabled
