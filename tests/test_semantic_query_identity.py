"""Query an existing generation through the production ranking and liveness checks."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcp_server.utils.semantic_indexer import SemanticIndexer


def _indexer(paths):
    indexer = object.__new__(SemanticIndexer)
    indexer._qdrant_available = True
    indexer.semantic_profile = SimpleNamespace(profile_id="fixture")
    indexer.collection = "fixture"
    indexer._embed_texts = Mock(return_value=[[1.0]])
    points = [
        SimpleNamespace(id=i, payload={"relative_path": path}, score=1 / i)
        for i, path in enumerate(paths, start=1)
    ]

    def query_points(**kwargs):
        offset = kwargs["offset"]
        return SimpleNamespace(points=points[offset : offset + kwargs["limit"]])

    indexer.qdrant = SimpleNamespace(query_points=Mock(side_effect=query_points))
    return indexer, points


@pytest.mark.parametrize(
    "paths",
    [
        ["pkg/A.py", "pkg/a.py"],
        [".config/app.py", "config/app.py"],
        ["pkg/a.py", "pkg/a.py", "pkg/b.py"],
    ],
)
def test_semantic_limit_counts_distinct_git_paths(paths):
    indexer, _ = _indexer(paths)
    results = indexer.search("waterfall", limit=2)
    assert [hit["relative_path"] for hit in results] == list(dict.fromkeys(paths))
    indexer._embed_texts.assert_called_once()


def test_code_intent_expansion_never_reduces_requested_limit():
    paths = [f"pkg/a{i}.py" for i in range(60)]
    indexer, _ = _indexer(paths)
    assert len(indexer.search("def foo", limit=60)) == 60


@pytest.mark.parametrize("method", ["search", "query_natural_language"])
def test_read_timeout_refuses_once_then_rechecks_live_generation(method, caplog):
    indexer, points = _indexer(["dead", "stale", "valid"])
    points[0].payload["is_deleted"] = True
    for point in points:
        point.payload["chunk_id"] = str(point.id)
    indexer.sqlite_store = SimpleNamespace(
        get_semantic_point_mappings=Mock(return_value={"3": "3"})
    )
    read = indexer.qdrant.query_points
    read.side_effect = [TimeoutError("private marker"), SimpleNamespace(points=points)]
    query = getattr(indexer, method)
    with pytest.raises(RuntimeError) as exc:
        query("waterfall", limit=5)
    assert "private marker" not in str(exc.value) + caplog.text
    assert read.call_count == 1
    assert [hit["relative_path"] for hit in query("waterfall", limit=5)] == ["valid"]
    assert read.call_count == 2
    indexer.sqlite_store.get_semantic_point_mappings.assert_called_once()


def test_local_mapping_failure_does_not_disable_future_queries():
    indexer, points = _indexer(["one.py"])
    points[0].payload["chunk_id"] = "one"
    indexer.sqlite_store = SimpleNamespace(
        get_semantic_point_mappings=Mock(
            side_effect=[RuntimeError("private mapping failure"), {"one": "1"}]
        )
    )
    with pytest.raises(RuntimeError, match="mapping"):
        indexer.search("waterfall")
    assert indexer.search("waterfall")[0]["relative_path"] == "one.py"


def test_stale_only_scan_cannot_report_a_false_miss_or_run_unbounded():
    indexer, points = _indexer(["one.py"] * 32)
    for point in points:
        point.payload["is_deleted"] = True
    with pytest.raises(RuntimeError, match="scan budget"):
        indexer.search("waterfall", limit=2)
    assert indexer.qdrant.query_points.call_count == 8
    assert indexer._qdrant_available


def test_document_query_preserves_weights_and_type_filter_on_pinned_api():
    indexer, points = _indexer(["a.py", "guide.md", "notes.txt"])
    points[1].payload["doc_type"] = "markdown"
    points[2].payload["doc_type"] = "text"
    rows = indexer.query_natural_language("waterfall", doc_types=["markdown"], include_code=False)
    assert [row["relative_path"] for row in rows] == ["guide.md"]
    assert rows[0]["weighted_score"] == points[1].score * indexer.DOCUMENT_TYPE_WEIGHTS["markdown"]


@pytest.mark.parametrize("method", ["search", "query_natural_language"])
def test_live_points_are_bound_to_individual_chunks_and_collection(tmp_path, method):
    from mcp_server.storage.sqlite_store import SQLiteStore

    indexer, points = _indexer(["wrong", "valid", "stale", "other", "legacy", "split", "bad_part"])
    store = indexer.sqlite_store = SQLiteStore(str(tmp_path / "identity.db"))
    try:
        for chunk, point_id in [("x", 1), ("y", 2), ("z", 5), ("z:part:0:2", 6), ("u", 7)]:
            store.upsert_semantic_point("fixture", chunk, point_id, "fixture")
        store.upsert_semantic_point("fixture", "w", 4, "older")
        points[0].payload["chunk_id"] = "y"
        points[1].payload["chunk_id"] = "y"
        points[2].payload["chunk_id"] = "x"
        points[3].payload["chunk_id"] = "w"
        points[4].payload["source_chunk_id"] = "z"
        points[5].payload.update(source_chunk_id="z", chunk_id="z:part:0:2")
        points[6].payload.update(source_chunk_id="u", chunk_id="u:part:0:2")
        hits = getattr(indexer, method)("waterfall", limit=10)
        assert [hit["relative_path"] for hit in hits] == ["valid", "legacy", "split"]
        hits = indexer.search("waterfall", source_chunk_ids=["z"])
        assert [hit["relative_path"] for hit in hits] == ["legacy", "split"]
    finally:
        store.close()


@pytest.mark.parametrize("doc_types", [None, ["markdown"], ["code", "markdown"]])
def test_document_eligibility_applies_before_the_limit(doc_types):
    indexer, points = _indexer(["a.py", "b.py", "guide.md"])
    points[1].payload["doc_type"] = "code"
    points[2].payload["doc_type"] = "markdown"
    hits = indexer.query_natural_language(
        "waterfall", limit=1, doc_types=doc_types, include_code=False
    )
    assert [hit["relative_path"] for hit in hits] == ["guide.md"]
    indexer._embed_texts.assert_called_once()
