"""The repository's own ``.mcp-index.json`` switch for indexing."""

import json
import logging
import threading
from pathlib import Path
from typing import Any, Optional, Set, Tuple

logger = logging.getLogger(__name__)

INDEX_CONFIG_NAME = ".mcp-index.json"
#: ``IndexSyncResult.code`` of a refusal caused by the setting.
INDEXING_DISABLED = "indexing_disabled"

_announced: Set[str] = set()
_announced_lock = threading.Lock()


def _load_config(repo_path: Path | str) -> Tuple[Any, Optional[str]]:
    """Return the file's JSON value, and why it cannot be used, without quoting the file."""
    config = Path(repo_path) / INDEX_CONFIG_NAME
    try:
        # Not a pipe or device: opening one could block a watcher thread.
        if not config.is_file():
            return {}, "it is not a regular file" if config.exists() else None
        # jq skips a byte order mark, so the hooks and this check agree.
        content = json.loads(config.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        return {}, f"invalid JSON at line {exc.lineno}, column {exc.colno}"
    except UnicodeDecodeError:
        return {}, "it is not UTF-8 text"
    except ValueError, RecursionError:
        return {}, "its JSON is too large or nested too deeply"
    except OSError as exc:
        return {}, exc.strerror or type(exc).__name__
    return content, None if isinstance(content, dict) else "it is not a JSON object"


def index_config_problem(repo_path: Path | str) -> Optional[str]:
    """Say why the repository's file is ignored; None if it is missing or usable."""
    return _load_config(repo_path)[1]


def indexing_disabled(repo_path: Path | str) -> bool:
    """Whether the repository sets the top-level ``enabled`` to JSON ``false``.

    Only that exact value counts. A missing, unreadable or malformed file, any
    other value, and a nested ``enabled`` (semantic search and GitHub artifacts
    have their own) leave indexing on.
    """
    content, _problem = _load_config(repo_path)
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
