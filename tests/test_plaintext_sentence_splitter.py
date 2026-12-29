"""Splitting plain text into sentences must not change the text."""

import itertools

import pytest

from mcp_server.plugins.plaintext_plugin.sentence_splitter import SentenceSplitter


@pytest.mark.parametrize(
    "sentences",
    [
        ["The value of pi is 3.14.", "Version 2.0 was released.", "It costs 10.50 now."],
        ["Wait.... what...... is this?", "Nothing."],
        ["Read https://example.com/a and www.example.org/bb first.", "Then stop."],
        ["Write to a@example.com or long.name@example.org today.", "Then stop."],
        ["Mail a@b.com,https://x.org/y now.", "Then stop."],
        ["See [me@x.com](https://x.com/a) first.", "Then stop."],
        ["Mail 1.5@b.com...https://x.org/2.5 now.", "Then stop."],
        ["Keep <<KEEP_0>> and <<KEEP_7>> and <<URL_0>> at 1.5 here.", "Then stop."],
        ["At 1.5 see https://example.com/x or a@example.com... and 22.75 too.", "Then stop."],
    ],
    ids=[
        "decimals",
        "ellipses",
        "urls",
        "emails",
        "email-then-url",
        "email-in-link",
        "all-touching",
        "literal-placeholder",
        "mixed",
    ],
)
def test_repeated_items_survive(sentences):
    assert SentenceSplitter().split_sentences(" ".join(sentences)) == sentences


def test_any_mix_of_touching_items_survives():
    """Every order of three neighbours, with and without something between them."""
    items = ["https://x.org/a.b", "www.x.org", "a@b.com", "1.5", "...", "<<KEEP_1>>", "<<URL_0>>"]
    splitter = SentenceSplitter()
    for parts in itertools.product(items, repeat=3):
        for joint in ("", ",", "(", " "):
            text = f"See {joint.join(parts)} now"
            assert " ".join(splitter.split_sentences(text)) == text
