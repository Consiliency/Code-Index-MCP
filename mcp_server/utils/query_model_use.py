"""Which models one read-only query called, so that repeating it calls none twice.

A query whose index changes while it runs is run once more. The second run reuses
the query vectors of the first. After any other model call there is no second run.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Hashable, Iterator, Optional


@dataclass
class QueryModelUse:
    repeatable: bool = True
    vectors: dict[Hashable, Any] = field(default_factory=dict)


_CURRENT: ContextVar[Optional[QueryModelUse]] = ContextVar("mcp_query_model_use", default=None)


@contextmanager
def track_model_use() -> Iterator[QueryModelUse]:
    """Follow the model calls of one query, over both of its runs."""
    use = QueryModelUse()
    token = _CURRENT.set(use)
    try:
        yield use
    finally:
        _CURRENT.reset(token)


def note_model_call() -> None:
    """Say, before the call, that a model is asked whose answer is not kept."""
    use = _CURRENT.get()
    if use is not None:
        use.repeatable = False


def kept_query_vector(key: Hashable, embed: Callable[[], Any]) -> Any:
    """Return what ``embed`` gave for ``key`` in this query, calling it only once."""
    use = _CURRENT.get()
    if use is None:
        return embed()
    if key not in use.vectors:
        # A failed call may have been paid for as well, and leaves nothing to reuse.
        repeatable, use.repeatable = use.repeatable, False
        use.vectors[key] = embed()
        use.repeatable = repeatable
    return use.vectors[key]
