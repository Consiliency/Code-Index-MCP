"""Query intent classification for routing search queries to the right backend."""

from __future__ import annotations

import re
from enum import IntEnum
from typing import Optional, Tuple


class QueryIntent(IntEnum):
    SYMBOL = 1  # Class/function/identifier lookup → route to symbols table
    LEXICAL = 2  # Keyword / multi-word text → BM25


_IDENTIFIER = r"[^\W\d]\w*"
_QUALIFIER = rf"(?:\.{_IDENTIFIER}|::~?{_IDENTIFIER})"
_KIND_PREFIX = re.compile(
    rf"^(class|def|function|func|interface|struct|type|enum|const|var|let)\s+"
    rf"({_IDENTIFIER}{_QUALIFIER}*)",
    re.IGNORECASE,
)


def classify(query: str) -> Tuple[QueryIntent, str, Optional[str]]:
    """Classify a query and return (intent, symbol_name, kind_hint).

    Returns:
        intent      — SYMBOL if the query looks like a symbol lookup, else LEXICAL
        symbol_name — cleaned symbol name to look up (stripped of keyword prefix)
        kind_hint   — 'class', 'function', etc. when inferrable, else None
    """
    q = query.strip()
    if not q:
        return QueryIntent.LEXICAL, q, None

    # Multi-word queries with no leading keyword are always LEXICAL
    # ("semantic preflight", "qdrant docker compose autostart", etc.)
    tokens = q.split()

    # --- Explicit keyword-prefixed patterns ---
    if match := _KIND_PREFIX.match(q):
        prefix, name = match.groups()
        kind = prefix.lower()
        if kind in {"const", "var", "let"}:
            return QueryIntent.SYMBOL, name, None
        if kind in {"def", "func"}:
            kind = "function"
        return QueryIntent.SYMBOL, name, kind

    # Preserve the whole route, including language-specific separators.
    if re.fullmatch(rf"{_IDENTIFIER}{_QUALIFIER}+", q):
        return QueryIntent.SYMBOL, q, None

    # --- Single-token patterns ---
    if len(tokens) == 1:
        # CamelCase (two or more words joined): MyClass, EnhancedDispatcher
        if re.match(r"^[A-Z][a-zA-Z0-9]+$", q) and re.search(r"[A-Z]", q[1:]):
            return QueryIntent.SYMBOL, q, "class"

        # ALL_CAPS constant: MAX_RETRIES
        if re.match(r"^[A-Z][A-Z0-9_]{2,}$", q):
            return QueryIntent.SYMBOL, q, None

        # snake_case identifier with at least one underscore and len > 3
        if re.match(r"^[a-z_][a-z0-9_]*$", q) and "_" in q and len(q) > 3:
            return QueryIntent.SYMBOL, q, "function"

    return QueryIntent.LEXICAL, q, None
