"""One document through every public step of the Markdown plugin."""

import json

import pytest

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


def _prose(name, lines):
    return "\n".join(
        f"Line {i} of {name} says something. It goes on, as text does" for i in range(lines)
    )


@pytest.mark.parametrize(
    "document",
    [
        "# Title\n\nintro\n\n## A\n\na\n\n#### Skipped\n\nb\n\n## C\n\nc\n",
        "# Title\n## Bare\n### Barer\n\ntext\n\n## Last one is bare\n",
        "Title\n=====\n\nintro\n\nUnder\n-----\n\ntext\n",
        "# Title\n\n```sh\n# no heading\n## nor this\n```\n\n## B\n\nb\n",
        "# Same\n\nsame\n\n# Same\n\nsame\n",
        "# Title\n\nshort\n\n" + _prose("long", 60) + "\n\nshort\n\n## B\n\n" + _prose("B", 40),
        "# Title\n\n" + _prose("a list", 300).replace("Line", "- item") + "\n\n# End\n\nend\n",
        "## Long line\n\n" + _prose("x", 99).replace("\n", " ") + "\n\n## B\n\nb\n",
    ],
)
def test_chunks_hold_every_text_once_and_in_order(tmp_path, document):
    shard = MarkdownPlugin().indexFile(tmp_path / "x.md", "---\ntitle: T\n---\n" + document)
    chunks = [chunk["content"] for chunk in shard["chunks"]]

    assert " ".join(chunks).split() == document.split()
    for line in document.split("\n"):
        if len(line) < 400:  # shorter than any chunk may be
            assert any(line in chunk for chunk in chunks), line
    assert max(map(len, chunks)) < 2000
    assert len({chunk["id"] for chunk in shard["chunks"]}) == len(chunks)


def test_a_chunk_names_the_section_of_its_text(tmp_path):
    text = "# Title\n\n## Install\n\npip\n\n### Linux\n\napt\n\n## Use\n\nrun\n"
    chunks = MarkdownPlugin().indexFile(tmp_path / "x.md", text)["chunks"]
    assert [(c["metadata"].section_hierarchy, c["content"]) for c in chunks] == [
        (["Install"], "# Title\n\n## Install\n\npip"),
        (["Linux"], "### Linux\n\napt"),
        (["Use"], "## Use\n\nrun"),
    ]


def test_text_before_the_first_heading_keeps_its_chunk(tmp_path):
    def chunks(text):
        shard = MarkdownPlugin().indexFile(tmp_path / "x.md", text)
        return [(c["metadata"].section_hierarchy, c["content"]) for c in shard["chunks"]]

    text = _prose("the start", 3)
    assert chunks(f"{text}\n\n# Title\n\nend\n") == [
        (["Title"], "# Title\n\nend"),
        ([], text + "\n"),
    ]
    assert chunks(text) == [([], text)]  # no heading at all
    assert chunks("Title\n=====\n") == []  # a heading alone


@pytest.mark.parametrize("marks", ["##", "# ## ### #### ##### ######"])
def test_the_result_grows_in_line_with_the_file(tmp_path, marks):
    """Every section used to hold the rest of the file, so it grew with the square (#228)."""
    levels = marks.split()

    def size(headings):
        text = "".join(
            f"{levels[i % len(levels)]} {i}\n\nsome words on release {i}\n\n"
            for i in range(headings)
        )
        return len(json.dumps(MarkdownPlugin().indexFile(tmp_path / "x.md", text), default=str))

    assert size(800) < 4.4 * size(200)


def test_many_short_lines_are_split_too(tmp_path):
    document = "# Title\n\n```\n" + "x\n" * 20_000 + "```\n"
    plugin = MarkdownPlugin(enable_semantic=False)
    chunks = plugin.indexFile(tmp_path / "a.md", document)["chunks"]
    strategy = plugin.chunk_strategy
    sizes = [strategy.token_estimator.estimate_tokens(chunk["content"]) for chunk in chunks]
    assert max(sizes) <= strategy.max_chunk_tokens + strategy.min_chunk_tokens
    assert sum(chunk["content"].count("x") for chunk in chunks) == 20_000
