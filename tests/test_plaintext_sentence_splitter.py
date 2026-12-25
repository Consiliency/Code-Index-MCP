"""Splitting plain text into sentences must not change the text."""

import pytest

from mcp_server.plugins.plaintext_plugin.sentence_splitter import SentenceSplitter


@pytest.mark.parametrize(
    "sentences",
    [
        ["The value of pi is 3.14.", "Version 2.0 was released.", "It costs 10.50 now."],
        ["Wait.... what...... is this?", "Nothing."],
        ["Read https://example.com/a and www.example.org/bb first.", "Then stop."],
        ["Write to a@example.com or long.name@example.org today.", "Then stop."],
        ["At 1.5 see https://example.com/x or a@example.com... and 22.75 too.", "Then stop."],
    ],
    ids=["decimals", "ellipses", "urls", "emails", "mixed"],
)
def test_repeated_items_survive(sentences):
    assert SentenceSplitter().split_sentences(" ".join(sentences)) == sentences
