"""A copied ledger does not grant the new generation ownership of older points."""

from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.storage.sqlite_store import SQLiteStore


def _seed(store):
    with store._get_connection() as conn:
        store._record_pending_vector_deletions(
            conn,
            [
                dict(profile_id="profile", collection=collection, chunk_id=chunk, point_id=point)
                for collection, chunk, point in [
                    ("pinned", "old", 41),
                    ("current", "dropped", 41),
                    ("current", "revived", 42),
                    (None, "unknown", 43),
                ]
            ],
        )
    store.upsert_semantic_point("profile", "revived", 42, "current")


@pytest.mark.parametrize("required", [False, True])
def test_generation_drain_never_touches_pinned_or_unknown_owners(tmp_path, required):
    path = str(tmp_path / "db")
    with closing(SQLiteStore(path)) as store:
        _seed(store)
    with closing(SQLiteStore(path)) as store:
        ctx = SimpleNamespace(
            staging=False,
            sqlite_store=store,
            registry_entry=SimpleNamespace(index_generation="new"),
        )
        sem = SimpleNamespace(collection="current", delete_remote_points=Mock())
        dispatcher = SimpleNamespace(
            _semantic_lease=lambda _: nullcontext(), _get_semantic_indexer=lambda _: sem
        )
        if required:
            EnhancedDispatcher._require_pending_vector_deletions_drained(dispatcher, ctx, sem)
        else:
            EnhancedDispatcher._drain_pending_vector_deletions(dispatcher, ctx)
        sem.delete_remote_points.assert_called_once_with([41], collection="current")
        assert [row["collection"] for row in store.get_pending_vector_deletions()] == [
            "pinned",
            None,
        ]


def test_owner_filter_and_failed_drain_keep_auditable_debt(tmp_path):
    with closing(SQLiteStore(str(tmp_path / "db"))) as store:
        _seed(store)
        failed = Mock(side_effect=OSError("offline"))
        result = store.drain_pending_vector_deletions(failed, only_collection="current")
        failed.assert_called_once_with("current", [41])
        assert result == {"groups_failed": 1, "rows_remaining": 4, "rows_drained": 0}
        summary = store.pending_vector_deletion_summary()
        assert {row["collection"]: row["rows"] for row in summary} == {
            "current": 2,
            "pinned": 1,
            None: 1,
        }
        assert all(row["oldest"] and row["profile_id"] == "profile" for row in summary)
        assert len(store.get_pending_vector_deletions(only_collection="current")) == 2
