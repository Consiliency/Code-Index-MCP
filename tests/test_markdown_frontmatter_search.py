from pathlib import Path

from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher import EnhancedDispatcher
from mcp_server.plugins.markdown_plugin.plugin import MarkdownPlugin


def test_markdown_frontmatter_search(repo_ctx: RepoContext) -> None:
    """Frontmatter values are searchable as text, without field-specific filters."""
    guide = repo_ctx.workspace_root / "guide.md"
    notes = repo_ctx.workspace_root / "notes.md"
    guide.write_text("---\ncategory: architecture\ndifficulty: beginner\n---\n# Guide\n")
    notes.write_text('---\nversion: "3.1"\ndate: 2024-01-15\nstatus: published\n---\n# Notes\n')
    dispatcher = EnhancedDispatcher(
        plugins=[MarkdownPlugin()],
        enable_advanced_features=False,
        semantic_search_enabled=False,
        memory_aware=False,
        multi_repo_enabled=False,
    )
    try:
        for path in (guide, notes):
            result = dispatcher.index_file(repo_ctx, path, do_semantic=False)
            assert result.status == "indexed", result.error
        for query, expected in (
            ("architecture", {guide}),
            ("beginner", {guide}),
            ('"3.1"', {notes}),
            ('"2024-01-15"', {notes}),
            ("published", {notes}),
            ("deprecated", set()),
        ):
            hits = repo_ctx.sqlite_store.search_code_fts(query)
            assert {Path(hit["file_path"]) for hit in hits} == expected, query
    finally:
        dispatcher.shutdown()
