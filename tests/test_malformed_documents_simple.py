"""Simple test for handling of malformed documents."""

from pathlib import Path

from mcp_server.plugins.markdown_plugin import MarkdownPlugin
from mcp_server.plugins.plaintext_plugin import PlainTextPlugin
from mcp_server.plugins.python_plugin.plugin import Plugin as PythonPlugin


def test_empty_documents():
    """Test handling of empty documents."""
    # Initialize plugins
    markdown_plugin = MarkdownPlugin(enable_semantic=False)
    plaintext_config = {
        "name": "plaintext",
        "code": "plaintext",
        "extensions": [".txt", ".text"],
        "file_pattern": r".*\.(txt|text)$",
    }
    plaintext_plugin = PlainTextPlugin(plaintext_config, enable_semantic=False)
    python_plugin = PythonPlugin()

    # Test empty markdown
    result = markdown_plugin.indexFile("empty.md", "")
    # Markdown always has at least a document symbol
    assert len(result["symbols"]) <= 1

    # Test empty plaintext
    result = plaintext_plugin.indexFile("empty.txt", "")
    # Plaintext also has at least a document symbol
    assert len(result["symbols"]) <= 1

    # Test empty Python
    result = python_plugin.indexFile("empty.py", "")
    # Should have no symbols for truly empty Python file
    assert len(result["symbols"]) == 0


def test_malformed_markdown():
    """Test handling of malformed Markdown."""
    plugin = MarkdownPlugin(enable_semantic=False)

    # Unclosed code block
    content1 = """# Test
    
```python
def test():
    print("unclosed code block")
    # No closing ```
    
# Next section
More content"""

    result1 = plugin.indexFile("test1.md", content1)
    symbols1 = {(symbol["kind"], symbol["symbol"]) for symbol in result1["symbols"]}
    assert {("heading", "Test"), ("function", "test")} <= symbols1

    # Invalid frontmatter
    content2 = """---
title: Test
author: [Invalid: YAML: Structure
---

# Valid Content
This should still be processed."""

    result2 = plugin.indexFile("test2.md", content2)
    symbols2 = {(symbol["kind"], symbol["symbol"]) for symbol in result2["symbols"]}
    assert ("heading", "Valid Content") in symbols2


def test_malformed_python():
    """Test handling of Python files with syntax errors."""
    plugin = PythonPlugin()

    # Missing colons
    content = """def test_function()
    print("missing colon")
    
class TestClass
    def method(self):
        pass"""

    result = plugin.indexFile("test.py", content)
    assert "TestClass" in [symbol["symbol"] for symbol in result["symbols"]]


def test_unicode_handling():
    """Test Unicode handling."""
    markdown_plugin = MarkdownPlugin(enable_semantic=False)

    # Unicode content
    content = """# Unicode Test 🚀

## Mathematics: ∑ ∏ ∫ ∂ ∇ ∆ ∞

Content with emojis: 😀 😎 🎉 🔥 💯

Café, naïve, résumé"""

    result = markdown_plugin.indexFile("unicode.md", content)
    assert "Unicode Test 🚀" in [symbol["symbol"] for symbol in result["symbols"]]

    # A heading without text of its own is in the chunk of the text after it
    chunks = markdown_plugin.chunk_document(content, Path("unicode.md"))
    assert len(chunks) == 1
    assert chunks[0].metadata.section_hierarchy == ["Mathematics: ∑ ∏ ∫ ∂ ∇ ∆ ∞"]
    assert chunks[0].content.startswith("# Unicode Test 🚀\n\n## Mathematics")
    assert "😀 😎 🎉 🔥 💯" in chunks[0].content
    assert "Café, naïve, résumé" in chunks[0].content


def test_extreme_cases():
    """Test extreme edge cases."""
    markdown_plugin = MarkdownPlugin(enable_semantic=False)

    # Very long line
    long_line = "This is a very long line " * 1000
    content = f"""# Title

{long_line}

## Section
Normal content."""

    result = markdown_plugin.indexFile("long.md", content)
    assert "Section" in [symbol["symbol"] for symbol in result["symbols"]]
    chunks = markdown_plugin.chunk_document(content, Path("long.md"))
    assert len(chunks) > 1
    assert "Normal content." in chunks[-1].content

    # Single character file
    result = markdown_plugin.indexFile("single.md", "#")
    assert [symbol["kind"] for symbol in result["symbols"]] == ["document"]


def test_error_recovery():
    """Test error recovery mechanisms."""
    plaintext_config = {
        "name": "plaintext",
        "code": "plaintext",
        "extensions": [".txt", ".text"],
        "file_pattern": r".*\.(txt|text)$",
    }
    plugin = PlainTextPlugin(plaintext_config, enable_semantic=False)

    # Binary content
    binary_content = "Some text\x00\x00\x00More text\xff\xff\xff"
    result = plugin.indexFile("binary.txt", binary_content)
    assert [chunk["content"] for chunk in result["chunks"]] == [binary_content]

    # Mixed line endings
    mixed_endings = "Line 1\r\nLine 2\rLine 3\nLine 4"
    result = plugin.indexFile("endings.txt", mixed_endings)
    text = "".join(chunk["content"] for chunk in result["chunks"])
    assert all(f"Line {number}" in text for number in range(1, 5))
