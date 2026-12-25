"""Unfinished Markdown must not stop a repository from being indexed."""

from __future__ import annotations

from pathlib import Path

import pytest

from mcp_server.plugins.markdown_plugin.document_parser import MarkdownParser
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git

UNFINISHED = {
    "unclosed code block": "```python\nneedle = 1\n",
    "empty heading": "## \n\nneedle text\n",
    "empty list item": "- \n- needle item\n",
    "empty numbered item": "1. \n2. needle item\n",
}


@pytest.fixture(params=UNFINISHED.values(), ids=UNFINISHED)
def draft(request) -> str:
    return f"# Draft\n\nbefore\n\n{request.param}"


def test_repository_with_unfinished_markdown_is_indexed(tmp_path, draft):
    """End to end, for a first build and for an update: the plugin runs in its sandbox."""
    repo, repo_id = build_temp_repo(
        tmp_path, "unfinished", seed_files={"good.md": "# Good\n\nhealthy text\n", "a.md": draft}
    )

    with boot_test_server(tmp_path, [repo], seed_indexes=False) as server:

        def found(word: str) -> set[str]:
            hits = server.call_tool(
                "search_code", {"repository": str(repo), "query": word, "semantic": False}
            )
            assert isinstance(hits, list), hits
            return {Path(hit["file"]).name for hit in hits}

        manager = GitAwareIndexManager(
            server.registry, server.dispatcher, server.repo_resolver, server.store_registry
        )
        built = manager.rebuild_repository_index(repo_id)
        assert (built.action, built.error) == ("full_index", None)
        assert found("healthy") == {"good.md"}
        assert found("needle") == {"a.md"}

        (repo / "b.md").write_text(draft)
        git(repo, "add", "b.md")
        git(repo, "commit", "-m", "second draft")
        updated = manager.sync_repository_index(repo_id)
        assert (updated.action, updated.error) == ("incremental_update", None)
        assert found("needle") == {"a.md", "b.md"}


def test_unclosed_code_block_runs_to_the_end():
    tree = MarkdownParser().parse("# T\n\n```python\nx = 1\n\n# not a heading\n")
    heading, code = tree["children"]
    assert (heading["type"], code["type"], code["lang"]) == ("heading", "code", "python")
    assert code["value"] == "x = 1\n\n# not a heading\n"


@pytest.mark.parametrize("line", ["## ", "- ", "* ", "+ ", "1. "])
def test_a_line_no_block_accepts_is_a_paragraph(line):
    tree = MarkdownParser().parse(f"before\n\n{line}\nafter")
    assert [node["type"] for node in tree["children"]] == ["paragraph", "paragraph"]
    assert tree["children"][1]["position"] == {"start": {"line": 3}, "end": {"line": 4}}
