"""One file its plugin cannot parse must not block the index (Consiliency/Code-Index-MCP#208).

Only a failure that belongs to the content of one file is tolerated. Plugin code
raises such an error where it runs, so it is classified there: in the sandbox
worker, which reports the result with the error, or in this process without a
sandbox. Timeouts, a lost worker and transport errors are raised by the host around
the plugin, never by it, so they are never classified.
"""

from __future__ import annotations

import platform
import re
import sqlite3
import sys
from functools import lru_cache
from importlib import metadata
from typing import Any, Dict, Iterable, Mapping, Optional

from .errors import MCPError

#: Key of the reason in a plugin's shard, in an error envelope of the sandbox worker
#: and in the ``metadata`` of the stored file row.
PARSE_FAILURE_KEY = "parse_failure"

#: The same in a shard and a file row, for a file whose plugin or chunker failed but
#: whose caller goes on without the lost part. Such a file never failed a build, so it
#: is listed but does not count towards the limit.
CHUNK_FAILURE_KEY = "chunk_failure"

#: In the ``metadata`` of a file row: its symbols have the names that the source declares.
#: Older versions stored node types, such as ``struct_item``, as names in these languages,
#: and left out C# names with letters such as ``ö`` (Consiliency/Code-Index-MCP#218). Java
#: types had their package in the name, and words in comments and calls were methods (#227).
#: C++ rows lacked many names, and so did C++ headers, which were read as C (#231): a ``c``
#: row counts only if it is a ``.h`` file. Most Dart members and functions had no row (#232).
#: So a row without the key is read again.
DECLARED_NAMES_KEY = "declared_names"
DECLARED_NAMES_LANGUAGES = (
    "c",
    "c_sharp",
    "cpp",
    "csharp",
    "dart",
    "java",
    "kotlin",
    "rust",
    "swift",
)
#: The same for Kotlin, whose rows got the key above while ``計算する`` was still stored as
#: ``する``. A key of its own, so that a version that knows only the first one is content.
WHOLE_NAMES_KEY = "whole_names"

#: In a shard and in the ``metadata`` of a file row: the grammar that the C plugin lacked for
#: a C++ header, which it read as C instead. The row is old as soon as the grammar loads.
MISSING_GRAMMAR_KEY = "missing_grammar"

#: In the ``metadata`` of a C++ symbol: another one of that name is the better answer. It
#: only announces something, or is a constructor, a field or an enumerator.
SECONDARY_KEY = "secondary"

#: Files one plugin may fail to parse in the whole index, not per update. Odd files
#: are rare: a parser's own test data, or generated text. A handful is one of those;
#: more points to a broken plugin, whose gaps nobody should have to find in search.
MAX_PARSE_FAILURES_PER_PLUGIN = 5

#: How much of the list a message shows, and how much of one name.
_SHOWN_NAMES = 5
_SHOWN_NAME_CHARS = 100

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


def is_environment_failure(exc: BaseException) -> bool:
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
    if isinstance(exc, _CONTENT_ERRORS) and not is_environment_failure(exc):
        return type(exc).__name__
    return None


def chunking_failure_reason(exc: Exception) -> Optional[str]:
    """The ``CHUNK_FAILURE_KEY`` of a file whose caller goes on after ``exc``.

    Any error counts, because none of them ever failed the build there. None if the
    chunker does not know the language at all.
    """
    name = type(exc).__name__
    return None if name == "LanguageNotFoundError" else name


def shown_names(names: Iterable[str], total: Optional[int] = None) -> str:
    """The first few file names on one line, and how many more there are.

    ``total`` counts files that may not be named as well.
    """
    names = list(names)
    shown = []
    for name in names[:_SHOWN_NAMES]:
        # A name can hold line breaks and other control characters.
        name = "".join(
            char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
            for char in name
        )
        if len(name) > _SHOWN_NAME_CHARS:
            name = f"{name[:_SHOWN_NAME_CHARS]}..."
        shown.append(name)
    more = (len(names) if total is None else total) - len(shown)
    if not shown:
        return ""
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def plugin_of(language: Optional[str]) -> str:
    """The plugin that parses ``language``: ``html`` and ``css`` share one."""
    from ..plugins.plugin_factory import SPECIFIC_PLUGIN_MODULES

    module = SPECIFIC_PLUGIN_MODULES.get(language or "")
    return module.rsplit(".", 1)[-1] if module else language or "unknown"


def too_many_parse_failures(
    failures: Iterable[Mapping[str, str]],
    stored_by_language: Mapping[str, int],
    *,
    first_build: bool,
) -> Optional[str]:
    """Say why the index must not be published, or None.

    ``failures`` are all files of the index whose plugin failed and
    ``stored_by_language`` counts all its files, so many small updates cannot get past
    the limit. A plugin that fails on all of several files is broken from the start:
    only the first build of an index asks that. Later the same state can come from
    deleting the last good file, which must not block the index.
    """
    failed: Dict[str, list[str]] = {}
    for entry in failures:
        failed.setdefault(plugin_of(entry["language"]), []).append(entry["path"])
    stored: Dict[str, int] = {}
    for language, count in stored_by_language.items():
        stored[plugin_of(language)] = stored.get(plugin_of(language), 0) + count
    for plugin, paths in sorted(failed.items()):
        everything = first_build and 1 < len(paths) >= stored.get(plugin, 0)
        if everything or len(paths) > MAX_PARSE_FAILURES_PER_PLUGIN:
            limit = (
                "a first build may not fail on all of them"
                if everything
                else f"at most {MAX_PARSE_FAILURES_PER_PLUGIN} may be published as text only"
            )
            return (
                f"{plugin} could not parse {len(paths)} of its {stored.get(plugin, 0)} files "
                f"({limit}): {shown_names(sorted(paths))}"
            )
    return None


def refusal_advice(error: Optional[str]) -> Optional[str]:
    """What to do if a recorded build error is the refusal above; leaves out file names.

    Another build would fail the same way until files change.
    """
    found = re.search(r"\w+ could not parse \d+ of its \d+ files \([^()]*\)", error or "")
    if found is None:
        return None
    return (
        f"The last build stopped because {found.group()}. Change these files or exclude them "
        "with `.mcp-index-ignore`, and commit; `mcp-index repository status` names the first few."
    )


def package_installed(name: str) -> bool:
    """Whether a new process, such as a sandbox worker, can import the package ``name``.

    ``importlib.util.find_spec`` answers from ``sys.modules``, so a server that once
    loaded a package would call it installed for ever (#233).
    """
    for finder in sys.meta_path:
        find_spec = getattr(finder, "find_spec", None)
        spec = find_spec(name, None) if find_spec is not None else None
        if spec is not None:
            return spec.loader is not None  # An emptied folder is left without a loader.
    return False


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
    """Files (path to language) with old symbol names, and listed files that these parser
    versions have not tried yet.

    Every version that failed stays recorded, so two servers of different versions on
    one index do not rebuild it in turns.
    """
    if not marker:
        return {}
    files = dict(marker.get("old_names", {}))
    if parser_versions() not in marker.get("tried_with", ()):
        files.update((entry["path"], entry["language"]) for entry in marker.get("files", ()))
    return files
