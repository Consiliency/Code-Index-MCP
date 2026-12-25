"""Ranking and embedding inputs must use observations from the selected project."""

import pytest

from mcp_server.indexer.hybrid_search import HybridSearch, HybridSearchConfig, SearchResult
from mcp_server.utils.semantic_indexer import SemanticIndexer


@pytest.mark.parametrize("filename", ["dispatcher_enhanced.py", "semantic_indexer.py"])
def test_an_unrelated_module_has_no_invented_responsibilities(filename):
    indexer = object.__new__(SemanticIndexer)
    text = indexer._build_file_embedding_text(
        f"client/{filename}",
        [{"symbol": "log", "kind": "function"}],
        [{"signature": "def log(event)", "content": "def log(event): pass"}],
    )
    assert "log" in text
    for invented in ("BM25", "EnhancedDispatcher", "treesitter", "extracts symbols"):
        assert invented not in text


@pytest.mark.parametrize("root", ["src", "unrelated/library"])
@pytest.mark.parametrize(
    ("query", "decoy", "evidence"),
    [
        ("artifact delta resolution", "delta_resolver.py", "artifact delta resolution"),
        ("semantic setup validate", "setup_commands.py", "validate semantic setup"),
        (
            "extract symbols from python using treesitter",
            "semantic_indexer.py",
            "extract symbols from python using treesitter",
        ),
    ],
)
def test_renamed_implementation_beats_a_namesake(root, query, decoy, evidence):
    indexer = object.__new__(SemanticIndexer)
    paths = [f"{root}/{decoy}", f"{root}/engine.py"]
    docs = ["def log(event): pass", evidence]
    rows = [
        {"relative_path": path, "score": 0.8, "content": body} for path, body in zip(paths, docs)
    ]
    best = indexer._rerank_query_results(query, rows, limit=1)[0]
    assert best["relative_path"] == paths[1]
    hybrid = object.__new__(HybridSearch)
    hybrid.config = HybridSearchConfig()
    hits = [SearchResult(path, path, 0.8, body, {}, "bm25") for path, body in zip(paths, docs)]
    assert hybrid._post_process_results(hits, limit=1, query=query)[0].filepath == paths[1]


def test_file_summary_stem_is_only_weak_filename_evidence() -> None:
    indexer = object.__new__(SemanticIndexer)
    query = "invoice routing"
    summary = {
        "relative_path": "invoice_routing.py",
        "kind": "file_summary",
        "symbol": "invoice_routing",
        "content": "",
        "embedding_text": "file invoice_routing.py\nmodule invoice routing",
        "score": 0.8,
    }
    implementation = {"relative_path": "engine.py", "content": query, "score": 0.8}
    ranked = indexer._rerank_query_results(query, [summary, implementation], limit=2)
    assert ranked[0]["relative_path"] == "engine.py"
    assert ranked[1]["score"] == pytest.approx(0.8 * 1.08)
    # A declaration named after its file still provides independent evidence.
    declaration = dict(summary, kind="function")
    ranked = indexer._rerank_query_results(query, [declaration, implementation], limit=2)
    assert ranked[0]["relative_path"] == "invoice_routing.py"


@pytest.mark.parametrize("score", [-0.10, 0.10])
def test_source_overlap_never_penalizes_a_match(score: float) -> None:
    query = "invoice routing"
    rows = [
        {"relative_path": "other.py", "score": score - 0.01, "content": "unrelated"},
        {"relative_path": "engine.py", "score": score, "content": query},
    ]
    indexer = object.__new__(SemanticIndexer)
    ranked = indexer._rerank_query_results(query, rows, limit=2)
    assert ranked[0]["relative_path"] == "engine.py"
    assert ranked[0]["score"] > score

    hybrid = object.__new__(HybridSearch)
    hybrid.config = HybridSearchConfig()
    hits = [
        SearchResult(
            row["relative_path"], row["relative_path"], row["score"], row["content"], {}, "bm25"
        )
        for row in rows
    ]
    assert hybrid._post_process_results(hits, limit=2, query=query)[0].filepath == "engine.py"
