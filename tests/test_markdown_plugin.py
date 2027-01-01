"""One document through every public step of the Markdown plugin."""

from mcp_server.plugins.markdown_plugin import MarkdownPlugin


def test_markdown_plugin(tmp_path):
    """Test the Markdown plugin functionality."""

    # Create a test Markdown file
    test_content = """---
title: Test Document
author: Test Author
tags: [test, markdown, plugin]
date: 2024-01-01
---

# Introduction

This is a test document for the Markdown plugin.

## Features

The plugin supports:

- Markdown parsing
- Frontmatter extraction
- Section detection
- Code block handling

```python
def hello_world():
    print("Hello, World!")
```

### Subsection

This is a subsection with more content.

## Another Section

More content here with **bold** and *italic* text.

| Column 1 | Column 2 |
|----------|----------|
| Data 1   | Data 2   |
| Data 3   | Data 4   |

[Link to example](https://example.com)

![Image alt text](image.png)
"""

    test_file = tmp_path / "test.md"
    test_file.write_text(test_content)
    plugin = MarkdownPlugin(enable_semantic=False)

    assert plugin.supports(str(test_file))

    metadata = plugin.extract_metadata(test_content, test_file)
    assert metadata.title == "Test Document"
    assert metadata.author == "Test Author"
    assert metadata.tags == ["test", "markdown", "plugin"]
    assert metadata.created_date == "2024-01-01"

    structure = plugin.extract_structure(test_content, test_file)
    assert structure.title == "Test Document"
    assert [(section.heading, section.level) for section in structure.sections] == [
        ("Introduction", 1),
        ("Features", 2),
        ("Subsection", 3),
        ("Another Section", 2),
    ]

    plain_text = plugin.parse_content(test_content, test_file)
    assert "This is a test document for the Markdown plugin." in plain_text
    assert "title: Test Document" not in plain_text

    result = plugin.indexFile(str(test_file), test_content)
    assert result["file"] == str(test_file)
    assert result["language"] == "markdown"
    symbols = {(symbol["kind"], symbol["symbol"]) for symbol in result["symbols"]}
    assert ("document", "Test Document") in symbols
    assert ("heading", "Another Section") in symbols
    assert ("function", "hello_world") in symbols


def test_chunks_of_a_file_do_not_depend_on_the_files_before_it(tmp_path):
    """A replaced sandbox worker starts without the files before, so it would show (#222)."""

    def document(paragraphs):
        return "# Title\n\n" + "\n\n".join(
            f"Paragraph {i} has some words that describe a thing." * 4 for i in range(paragraphs)
        )

    def chunks(plugin, paragraphs):
        shard = plugin.indexFile(tmp_path / f"{paragraphs}.md", document(paragraphs))
        return [chunk["content"] for chunk in shard["chunks"]]

    sizes = (10, 100, 400)  # below 2,000 tokens, up to 10,000, above
    alone = {size: chunks(MarkdownPlugin(), size) for size in sizes}
    longest = [max(len(chunk) for chunk in alone[size]) for size in sizes]
    assert longest == sorted(set(longest)), "the three sizes have their own limits"

    plugin = MarkdownPlugin()
    for size in (*sizes, *reversed(sizes), 400, 100):
        assert chunks(plugin, size) == alone[size]
