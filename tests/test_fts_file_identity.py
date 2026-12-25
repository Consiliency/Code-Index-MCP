"""Numeric-looking paths must never be interpreted as integer keys."""

import pytest

from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.fuzzy_indexer import FuzzyIndexer


@pytest.fixture
def distinct_owners(tmp_path):
    store = SQLiteStore(str(tmp_path / "index.db"))
    repo = store.create_repository(str(tmp_path), "demo")
    first = store.store_file(repo, tmp_path / "a.py", "a.py", language="python")
    assert first == 1
    store.store_file(repo, tmp_path / "b.py", "b.py", language="javascript")
    assert store.move_file("b.py", "1", repo, "hash")
    with store._get_connection() as conn:
        conn.executemany(
            "INSERT INTO fts_code(content,file_id) VALUES (?,?)",
            [("alpha", first), ("beta", "1"), ("gamma", "01")],
        )
    try:
        yield store, repo
    finally:
        store.close()


@pytest.mark.parametrize(
    "reader,column", [("search_code_fts", "file_path"), ("search_bm25", "filepath")]
)
def test_fts_keeps_integer_and_legacy_text_distinct(distinct_owners, tmp_path, reader, column):
    store, _ = distinct_owners
    # The renamed file reports its stored absolute path; an ownerless key reports itself.
    for token, expected in (
        ("alpha", str(tmp_path / "a.py")),
        ("beta", str(tmp_path / "1")),
        ("gamma", "01"),
    ):
        rows = getattr(store, reader)(token)
        assert [row[column] for row in rows] == [expected]
    assert store.search_bm25("alpha", languages=["javascript"]) == []


@pytest.mark.parametrize("action", ["delete_id", "delete_path", "refresh", "fuzzy"])
def test_updates_only_remove_the_requested_identity(distinct_owners, action):
    store, repo = distinct_owners
    if action == "delete_id":
        assert store.remove_file("a.py", repo)
    elif action == "delete_path":
        assert store.remove_file("1", repo)
    elif action == "refresh":
        store._refresh_fts_code_for_file(1)
    else:
        FuzzyIndexer(store).add_file("1", "new")
    remaining = "beta" if action in {"delete_id", "refresh"} else "alpha"
    with store._get_connection() as conn:
        tokens = {row[0] for row in conn.execute("SELECT content FROM fts_code")}
    assert remaining in tokens
    assert "gamma" in tokens
    assert ("alpha" if remaining == "beta" else "beta") not in tokens
