"""One file its plugin cannot parse must not block the index (Consiliency/Code-Index-MCP#208).

Only a failure that belongs to the content of one file is tolerated. Plugin code
raises such an error where it runs, so it is classified there: in the sandbox
worker, which reports the result with the error, or in this process without a
sandbox. Timeouts, a lost worker and transport errors are raised by the host around
the plugin, never by it, so they are never classified.
"""

from __future__ import annotations

import platform
import sqlite3
from functools import lru_cache
from importlib import metadata
from typing import Any, Dict, Iterable, Mapping, Optional

from .errors import MCPError

#: Key of the reason in a plugin's shard, in an error envelope of the sandbox worker
#: and in the ``metadata`` of the stored file row.
PARSE_FAILURE_KEY = "parse_failure"

#: Files one plugin may fail to parse in the whole index, not per update. Odd files
#: are rare: a parser's own test data, or generated text. A handful is one of those;
#: more points to a broken plugin, whose gaps nobody should have to find in search.
#: It also keeps the list short enough to show in full in every answer.
MAX_PARSE_FAILURES_PER_PLUGIN = 5

#: What Python raises when code meets content it was not written for.
_CONTENT_ERRORS = (
    RecursionError,
    ArithmeticError,
    AssertionError,
    AttributeError,
    LookupError,
    NameError,
    SyntaxError,
    TypeError,
    ValueError,
)
#: Never the fault of one file. ``OSError`` includes ``TimeoutError``; ``MCPError``
#: includes sandbox violations and timeouts.
_ENVIRONMENT_ERRORS = (MemoryError, OSError, ImportError, sqlite3.Error, MCPError)


def _is_environment_failure(exc: BaseException) -> bool:
    """True if ``exc``, or any error it was raised from or during, is one."""
    pending, seen = [exc], set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, _ENVIRONMENT_ERRORS) or not isinstance(current, Exception):
            return True
        pending += [err for err in (current.__cause__, current.__context__) if err is not None]
    return False


def parse_failure_reason(exc: BaseException) -> Optional[str]:
    """Name the error if a plugin failed on the content of a file, else None.

    An error of an unknown kind is not tolerated. The message is left out, because it
    can quote the file.
    """
    details = getattr(exc, "details", None)
    if isinstance(exc, MCPError) and isinstance(details, dict):
        # The worker classified its own error; see ``worker_main``.
        reason = details.get(PARSE_FAILURE_KEY)
        return reason if isinstance(reason, str) and reason else None
    if isinstance(exc, _CONTENT_ERRORS) and not _is_environment_failure(exc):
        return type(exc).__name__
    return None


def chunking_failure_reason(exc: Exception) -> Optional[str]:
    """The reason to record for a file that is kept without its chunks.

    For callers that go on after the chunker failed. Raises ``exc`` again when it is
    not about the file; None if the chunker does not know the language at all.
    """
    if _is_environment_failure(exc):
        raise exc
    name = type(exc).__name__
    return None if name == "LanguageNotFoundError" else name


def plugin_of(language: Optional[str]) -> str:
    """The plugin that parses ``language``: ``html`` and ``css`` share one."""
    from ..plugins.plugin_factory import SPECIFIC_PLUGIN_MODULES

    module = SPECIFIC_PLUGIN_MODULES.get(language or "")
    return module.rsplit(".", 1)[-1] if module else language or "unknown"


def too_many_parse_failures(
    failures: Iterable[Mapping[str, str]], stored_by_language: Mapping[str, int]
) -> Optional[str]:
    """Say why the index must not be published, or None.

    ``failures`` are all files of the index that failed and ``stored_by_language``
    counts all its files, so many small updates cannot get past the limit.
    """
    failed: Dict[str, list[str]] = {}
    for entry in failures:
        failed.setdefault(plugin_of(entry["language"]), []).append(entry["path"])
    stored: Dict[str, int] = {}
    for language, count in stored_by_language.items():
        stored[plugin_of(language)] = stored.get(plugin_of(language), 0) + count
    for plugin, paths in sorted(failed.items()):
        everything = 1 < len(paths) >= stored.get(plugin, 0)
        if everything or len(paths) > MAX_PARSE_FAILURES_PER_PLUGIN:
            shown = ", ".join(sorted(paths)[: MAX_PARSE_FAILURES_PER_PLUGIN + 1])
            return (
                f"{plugin} could not parse {len(paths)} of its {stored.get(plugin, 0)} files "
                f"(at most {MAX_PARSE_FAILURES_PER_PLUGIN}, and never all of several, may be "
                f"published as text only): {shown}"
            )
    return None


@lru_cache(maxsize=1)
def parser_versions() -> str:
    """Versions that decide how a file is parsed. The plugins ship with this package."""
    versions = [f"python {platform.python_version()}"]
    for package in (
        "index-it-mcp",
        "treesitter-chunker",
        "tree-sitter",
        "tree-sitter-language-pack",
        "javalang",
    ):
        try:
            versions.append(f"{package} {metadata.version(package)}")
        except metadata.PackageNotFoundError:
            versions.append(f"{package} none")
    return "; ".join(versions)


def files_to_retry(marker: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """Listed files (path to language) that these parser versions have not tried yet.

    Every version that failed stays recorded, so two servers of different versions on
    one index do not rebuild it in turns.
    """
    if not marker or parser_versions() in marker.get("tried_with", ()):
        return {}
    return {entry["path"]: entry["language"] for entry in marker.get("files", ())}
