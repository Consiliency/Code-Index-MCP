"""Project-independent lexical evidence shared by semantic and hybrid ranking."""

from __future__ import annotations

import re
from pathlib import PurePosixPath


def _words(text: str) -> list[str]:
    """Split identifiers, paths and prose consistently for scoring only."""
    return re.findall(r"[^\W_]{3,}", text.casefold())


def overlap_multiplier(query: str, path: str, evidence: str) -> float:
    """Reward query coverage and phrases corroborated by the source itself."""
    query_words = _words(query)
    if not query_words:
        return 1.0
    name = _words(PurePosixPath(path.replace("\\", "/")).stem)
    body = _words(evidence[:8192])
    # Prefixes provide a weak match across inflections. Never use these
    # for file identity, lexical admission or exact symbol lookup.
    terms = {word[:5] for word in query_words}
    matched = terms.intersection(word[:5] for word in body)
    named = terms.intersection(word[:5] for word in name)
    coverage = len(matched) / len(terms)

    # Prefer coverage of all query terms, or a compound name whose
    # parts are also present there. Empty namesakes get no phrase credit.
    pairs = {(left[:5], right[:5]) for left, right in zip(query_words, query_words[1:])}
    compound = any(
        (left[:5], right[:5]) in pairs and left[:5] in matched and right[:5] in matched
        for left, right in zip(name, name[1:])
    )
    return (
        1.0
        + 0.4 * coverage**2
        + 0.04 * min(len(named), 3)
        + 0.16 * min(len(named & matched), 2)
        + (0.32 if compound or (len(terms) >= 3 and matched == terms) else 0.0)
    )


def apply_overlap_bonus(score: float, query: str, path: str, evidence: str) -> float:
    """Reward overlap on either side of zero while preserving the score's sign."""
    multiplier = overlap_multiplier(query, path, evidence)
    return score * multiplier if score >= 0 else score / multiplier
