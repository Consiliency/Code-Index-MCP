"""README may only name CLI commands and options that exist."""

import re
import shlex
from pathlib import Path

import click
import pytest

from mcp_server.cli import cli
from mcp_server.cli.__main__ import _cli as module_cli

README = Path(__file__).resolve().parents[2] / "README.md"
SHELLS = {"", "bash", "sh", "shell", "console"}
PROGRAMS = (
    (re.compile(r"(?:^|(?<=[\s`(]))(?:mcp-index|index-it-mcp)(?=\s+[a-z-])"), cli),
    (re.compile(r"python3? -m mcp_server\.cli(?=\s+[a-z-])"), module_cli),
)


def _snippets(text: str) -> list[str]:
    """Return shell-block command lines and inline code spans."""
    found, shell, prose = [], None, []
    for line in text.splitlines():
        fence = re.match(r"\s*```(\w*)", line)
        if fence:
            language = fence.group(1)
            # An opening fence with a language always starts a new block.
            shell = language in SHELLS if shell is None or language else None
        elif shell is None:
            prose.append(line)
        elif shell and not line.lstrip().startswith("#"):
            found.append(line.rstrip("\\"))
    return found + re.findall(r"`([^`\n]+)`", "\n".join(prose))


def _problem(root: click.Command, arguments: str) -> str | None:
    """Return the first word that the command tree does not accept."""
    lexer = shlex.shlex(arguments, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    command = root
    for word in lexer:
        if set(word) <= set("();<>|&"):
            break
        if word.startswith("-"):
            option = word.split("=", 1)[0]
            known = {name for p in command.params for name in (*p.opts, *p.secondary_opts)}
            if option != "--help" and option not in known:
                return option
        elif isinstance(command, click.Group):
            if word not in command.commands:
                return word
            command = command.commands[word]
    return None


def _unknown(text: str) -> list[str]:
    found = []
    for snippet in _snippets(text):
        for pattern, root in PROGRAMS:
            for match in pattern.finditer(snippet):
                problem = _problem(root, snippet[match.end() :])
                if problem:
                    found.append(f"{problem!r} in {snippet.strip()!r}")
    return found


def test_readme_names_only_existing_cli_commands_and_options():
    assert _unknown(README.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "command",
    [
        "mcp-index hooks install",
        "mcp-index repository sync --no-such-option",
        "python -m mcp_server.cli repository sync",
    ],
)
def test_check_detects_a_missing_command_or_option(command):
    assert _unknown(f"```bash\n{command}\n```\n")
    assert _unknown(f"Run `{command}` first.\n")


def test_check_accepts_real_commands():
    text = "```bash\ncd repo && mcp-index repository sync --force-full | tee log  # full\n```\n"
    assert _unknown(text) == []
