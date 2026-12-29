import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

# With MCP_ALLOWED_ROOTS set, a search reads this many hits, or its own limit if that is higher.
MAX_CANDIDATES = 1000


def parse_allowed_roots(raw_roots: str) -> tuple[Path, ...]:
    """Parse MCP_ALLOWED_ROOTS into canonical paths.

    The canonical separator is os.pathsep (":" on Unix, ";" on Windows).
    Comma-separated values are accepted only as a legacy fallback.
    """
    raw_roots = raw_roots.strip()
    if not raw_roots:
        return ()

    if os.pathsep in raw_roots:
        parts = raw_roots.split(os.pathsep)
    elif "," in raw_roots:
        parts = raw_roots.split(",")
    else:
        parts = [raw_roots]

    return resolve_allowed_roots(tuple(part.strip() for part in parts if part.strip()))


@lru_cache(maxsize=1)
def resolve_allowed_roots(raw_roots: tuple[str, ...]) -> tuple[Path, ...]:
    return tuple(Path(os.path.realpath(os.path.expanduser(r))) for r in raw_roots)


def path_within_allowed(candidate: Path, roots: Optional[tuple[Path, ...]] = None) -> bool:
    if roots is None:
        return False
    # realpath follows symlinks — detects escape through symlinks without .resolve() on candidate
    candidate_real = os.path.realpath(os.fspath(candidate.expanduser()))
    for root in roots:
        try:
            common = os.path.commonpath([candidate_real, os.fspath(root)])
            if Path(common) == root:
                return True
        except ValueError:
            continue
    return False


def configured_roots() -> tuple[Path, ...]:
    """The roots in MCP_ALLOWED_ROOTS, or none when it is unset or empty."""
    return parse_allowed_roots(os.environ.get("MCP_ALLOWED_ROOTS", ""))


def may_show(path: str | Path | None, base: str | Path | None = None) -> bool:
    """Whether an answer may include this file: always, unless MCP_ALLOWED_ROOTS is set.

    A relative path belongs to ``base``, or to the working directory without one.
    """
    roots = configured_roots()
    if not roots:
        return True
    if not path:
        return False
    return path_within_allowed(Path(base or "") / path, roots)


def hit_path(hit: Any) -> str | None:
    """The file of a search hit, whichever of the usual names its reader gives it."""
    keys = ("file", "file_path", "filepath", "relative_path", "path")
    if isinstance(hit, dict):
        return next((hit[key] for key in keys if hit.get(key)), None)
    return next((value for key in keys if (value := getattr(hit, key, None))), None)


def shown_hits(
    fetch: Callable[[int], Iterable[Any]],
    limit: int,
    base: str | Path | None = None,
    path: Callable[[Any], str | Path | None] = hit_path,
    *,
    cut: bool = True,
) -> list[Any]:
    """The hits of ``fetch(limit)``, or with MCP_ALLOWED_ROOTS those whose file may be shown.

    The roots always cost one read of MAX_CANDIDATES hits, so that neither the answer nor the
    work depends on what was left out. A caller that ranks the hits itself passes ``cut=False``
    and applies its limit afterwards.
    """
    if not configured_roots():
        return list(fetch(limit))
    hits = fetch(max(limit, MAX_CANDIDATES))
    shown = [hit for hit in hits if may_show(path(hit), base)]
    return shown[:limit] if cut else shown


def nothing_found(message: str) -> str:
    """Add a sentence that depends only on the setting, never on what was left out."""
    if not configured_roots():
        return message
    return f"{message}. MCP_ALLOWED_ROOTS is set, so files outside it are left out."
