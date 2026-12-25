"""``mcp-index grammars``: prefetch and verify tree-sitter grammars.

tree-sitter-language-pack 1.20 downloads parser libraries on first use. Run
``mcp-index grammars prefetch`` while network access is available (install,
image build, CI) so indexing never depends on a first-use download
(Consiliency/Code-Index-MCP#115). The command first caches the platform parser
bundle through treesitter-chunker 8's verified prewarm, so the grammars are
extracted from an archive whose size and SHA-256 match the pinned release.
"""

from __future__ import annotations

import json
import sys
from typing import Optional, Tuple

import click

_CACHE_DIR_HELP = (
    "Cache root for parser libraries (default: $TREE_SITTER_LANGUAGE_PACK_CACHE_DIR, "
    "else $XDG_CACHE_HOME, else ~/.cache). Runtime processes must resolve the same root."
)


@click.group("grammars")
def grammars() -> None:
    """Manage the tree-sitter grammar cache used for parsing."""


@grammars.command("prefetch")
@click.option("--cache-dir", type=click.Path(file_okay=False), default=None, help=_CACHE_DIR_HELP)
@click.option(
    "--language",
    "languages",
    multiple=True,
    help="Grammar name to fetch (repeatable). Defaults to every registry grammar.",
)
@click.option(
    "--export-libs",
    type=click.Path(file_okay=False),
    default=None,
    help=(
        "Also copy the parser libraries into this shared, world-readable directory; "
        "set TREE_SITTER_LANGUAGE_PACK_LIBS_DIR to it at runtime (images, multi-user hosts)."
    ),
)
@click.option(
    "--prewarm/--no-prewarm",
    "prewarm",
    default=True,
    show_default=True,
    help=(
        "First cache the pinned, checksum-verified parser bundle for this platform, "
        "so grammars are extracted from it instead of downloaded on first use. "
        "Disable only on a platform without a verified bundle."
    ),
)
@click.option(
    "--prewarm-deadline",
    type=click.FloatRange(min=0, min_open=True),
    default=None,
    help="Wall-clock budget in seconds for the verified bundle (default: 300).",
)
def prefetch_command(
    cache_dir: Optional[str],
    languages: Tuple[str, ...],
    export_libs: Optional[str],
    prewarm: bool,
    prewarm_deadline: Optional[float],
) -> None:
    """Cache the verified parser bundle, extract every registry grammar, verify each parses."""
    from mcp_server.utils import grammar_cache

    root = grammar_cache.configure_cache_dir(cache_dir)
    if prewarm:
        deadline = (
            prewarm_deadline
            if prewarm_deadline is not None
            else grammar_cache.PREWARM_DEADLINE_SECONDS
        )
        try:
            archive = grammar_cache.prewarm_bundle(deadline)
        except grammar_cache.GrammarPrewarmError as exc:
            click.echo(f"Verified grammar prewarm failed: {exc}", err=True)
            sys.exit(1)
        click.echo(f"Verified parser bundle: {archive}")
    requested = list(languages) or None
    try:
        names = grammar_cache.prefetch(requested)
    except Exception as exc:  # noqa: BLE001 - surface the pack's download error
        click.echo(f"Grammar prefetch failed: {type(exc).__name__}: {exc}", err=True)
        sys.exit(1)
    check = grammar_cache.verify(names, offline=True)
    click.echo(f"Cache root: {root}")
    click.echo(f"Parser libraries: {grammar_cache.effective_cache_dir()}")
    click.echo(f"Prefetched and verified {len(check.loaded)}/{len(names)} grammars.")
    if check.ok and export_libs:
        try:
            copied = grammar_cache.export_libs(export_libs)
        except grammar_cache.UnsafeLibsDirError as exc:
            click.echo(f"Refusing to export parser libraries: {exc}", err=True)
            sys.exit(1)
        click.echo(
            f"Exported {len(copied)} parser libraries to {export_libs}; "
            f"set {grammar_cache.LIBS_DIR_ENV}={export_libs} at runtime."
        )
    if not check.ok:
        for name, reason in sorted(check.failed.items()):
            click.echo(f"  FAILED {name}: {reason}", err=True)
        sys.exit(1)


@grammars.command("check")
@click.option("--cache-dir", type=click.Path(file_okay=False), default=None, help=_CACHE_DIR_HELP)
@click.option("--language", "languages", multiple=True, help="Grammar name to check (repeatable).")
@click.option("--json", "as_json", is_flag=True, help="Emit a JSON report.")
def check_command(cache_dir: Optional[str], languages: Tuple[str, ...], as_json: bool) -> None:
    """Verify grammars load and parse from the cache without downloading."""
    from mcp_server.utils import grammar_cache

    root = grammar_cache.configure_cache_dir(cache_dir)
    check = grammar_cache.verify(list(languages) or None, offline=True)
    # The pack loads TREE_SITTER_LANGUAGE_PACK_LIBS_DIR first with no ownership
    # check, so an unsafe libs dir fails the check (#116 review N1).
    libs_problems = grammar_cache.libs_dir_problems()
    ok = check.ok and not libs_problems
    if as_json:
        libs = grammar_cache.libs_dir()
        click.echo(
            json.dumps(
                {
                    "cache_root": str(root) if root else None,
                    "parser_libraries": grammar_cache.effective_cache_dir(),
                    "libs_dir": str(libs) if libs else None,
                    "libs_dir_problems": libs_problems,
                    "loaded": check.loaded,
                    "failed": check.failed,
                    "ok": ok,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        click.echo(f"Parser libraries: {grammar_cache.effective_cache_dir()}")
        click.echo(f"{len(check.loaded)} grammars load offline; {len(check.failed)} missing.")
        for name, reason in sorted(check.failed.items()):
            click.echo(f"  MISSING {name}: {reason}", err=True)
        for problem in libs_problems:
            click.echo(f"  UNSAFE {grammar_cache.LIBS_DIR_ENV}: {problem}", err=True)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover - `python -m` entry for image builds
    grammars()
