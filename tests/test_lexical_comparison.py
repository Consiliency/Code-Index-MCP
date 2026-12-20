"""Tiny offline checks. Never load or score the checked-in queries."""

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mcp_server.benchmarks import lexical_comparison as comparison
from mcp_server.benchmarks import retrieval_eval_harness as harness


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture
def corpus(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--object-format=sha1")
    files = {"src/Widget.py": "widget()", "src/.nested/other.py": "pass", "README.md": "widget"}
    for path, body in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-qm",
        "snapshot",
        "--no-gpg-sign",
    )
    commit = _git(repo, "rev-parse", "HEAD")
    (repo / "src/Widget.py").write_text("pass")
    (repo / "src/.nested/other.py").write_text("widget()")

    root = tmp_path / "eval"
    run = root / "runs/inferbound-v10"
    run.mkdir(parents=True)
    queries = [
        {"id": "main", "query": "widget", "relevant_doc_ids": ["src/Widget.py"]},
        # Either exclusion mechanism must work before reading query text or labels.
        {"id": "flagged", "holdout": True},
        {"id": "reserved", "holdout": False},
    ]
    (root / harness.QUERIES_FILE).write_text("".join(json.dumps(q) + "\n" for q in queries))
    (root / harness.THRESHOLDS_FILE).write_text("{}")
    checksums = {
        "dataset_sha256": harness.sha256_file(root / harness.QUERIES_FILE),
        "thresholds_sha256": harness.sha256_file(root / harness.THRESHOLDS_FILE),
        "corpus_sha256": harness.sha256_bytes(b"src/.nested/other.py\nsrc/Widget.py"),
    }
    manifest = dict(checksums, holdout_query_ids=["reserved"], review={"signed": True})
    (root / harness.MANIFEST_FILE).write_text(json.dumps(manifest))
    inventory = dict(
        commit=commit,
        doc_count=2,
        included_globs=["src/**/*.py"],
        corpus_sha256=checksums["corpus_sha256"],
    )
    (root / harness.CORPUS_FILE).write_text(json.dumps(inventory))
    perfect = {"ndcg@10": 1.0, "mrr": 1.0, "recall@50": 1.0}
    archive = {
        "corpus_commit": commit,
        "bound_checksums": checksums,
        "n_queries_main": 1,
        "arms_ran": {"lexical": {"metrics": {"depths": {"50": perfect}}}},
    }
    (run / "result.json").write_text(json.dumps(archive))
    return repo, root


def test_repeatable_main_only_with_exact_commit_and_no_artifact_writes(
    corpus: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, root = corpus
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    calls = []
    original = comparison.lexical_baseline.BM25PathRanker.rank

    def observed(self: Any, text: str) -> list[str]:
        calls.append(text)
        return original(self, text)

    monkeypatch.setattr(comparison.lexical_baseline.BM25PathRanker, "rank", observed)
    result = comparison.run_comparison(repo, root)
    assert calls == ["widget"] * 4  # one full replay plus three independent calls
    assert result == comparison.run_comparison(repo, root)
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    assert result["corpus_tree"] == _git(repo, "rev-parse", "HEAD^{tree}")
    assert result["corpus_doc_count"] == 2
    assert result["unbounded_path_replay"]["all_queries"] == result["archived_path_metrics"]
    assert set(result["arms"]) == {"paths", "body", "fielded"}
    for budgets in result["arms"].values():
        assert set(budgets) == {"20", "50", "100"}
        for run in budgets.values():
            assert list(run["queries"]) == ["main"]
            assert run["queries"]["main"]["returned"] == 1
            assert run["n_returned_under_50"] == 1
            assert run["all_queries"]["ndcg@10"] == 1
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_missing_commit_and_missing_blob_fail_closed(
    corpus: tuple[Path, Path], tmp_path: Path
) -> None:
    repo, root = corpus
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q")
    with pytest.raises(harness.FrozenEvalError, match="Local corpus unavailable"):
        comparison.run_comparison(empty, root)
    oid = _git(repo, "rev-parse", "HEAD:src/Widget.py")
    (repo / ".git/objects" / oid[:2] / oid[2:]).unlink()
    with pytest.raises(harness.FrozenEvalError, match="Git blob"):
        comparison.run_comparison(repo, root)


@pytest.mark.parametrize(
    "changes", [{"doc_count": 3}, {"included_globs": ["src/*.py", "*.md"]}, {"commit": "HEAD"}]
)
def test_rejects_wrong_snapshot(corpus: tuple[Path, Path], changes: dict[str, Any]) -> None:
    repo, root = corpus
    path = root / harness.CORPUS_FILE
    path.write_text(json.dumps(json.loads(path.read_text()) | changes))
    with pytest.raises(harness.FrozenEvalError, match="mismatch|disagree"):
        comparison.run_comparison(repo, root)


def test_fielded_spelling_parts_qualifiers_and_paths() -> None:
    docs = {
        ".pkg/A.py": "owner read_cache tokenBucket",
        ".pkg/a.py": "owner.read_cache tokenBucket",
        "pkg/A.py": "owner read cache token_bucket",
        "pkg/pathOnly.py": "pass",
    }
    with closing(sqlite3.connect(":memory:")) as db:
        comparison._index(db, iter(docs.items()))
        fielded = comparison._fts(db, list(docs), "fielded")
        body = comparison._fts(db, list(docs), "body")
        assert fielded("owner.read_cache", 1) == [".pkg/a.py"]
        assert fielded("read_cache", 1) == [".pkg/A.py"]
        assert set(fielded("bucket", 10)) == set(list(docs)[:3])
        assert body("bucket", 10) == ["pkg/A.py"]
        assert fielded("pathOnly", 10) == ["pkg/pathOnly.py"]
        assert body("pathOnly", 10) == []
        assert fielded('"()?!', 10) == []


@pytest.mark.parametrize("table", ["body", "fielded"])
def test_independent_sql_limits_ties_and_truncation(table: str) -> None:
    paths = [f"item{i:03}.py" for i in range(101)]
    queries = [{"id": "q", "query": "common", "relevant_doc_ids": [paths[50]]}]
    with closing(sqlite3.connect(":memory:")) as db:
        comparison._index(db, ((path, "common") for path in paths))
        rank = comparison._fts(db, paths, table)
        assert rank("common", 100) == paths[:100]
        statements = []
        db.set_trace_callback(statements.append)
        runs = [comparison._evaluate(queries, set(paths), rank, k) for k in (20, 50, 100)]
        assert [sql.split()[-1] for sql in statements if sql.startswith("SELECT rowid, bm25")] == [
            "20",
            "50",
            "100",
        ]
    assert [r["queries"]["q"]["returned"] for r in runs] == [20, 50, 100]
    assert [r["recall@50_truncated_by_budget"] for r in runs] == [True, False, False]
    assert "recall@50" not in runs[0]["all_queries"]
    assert runs[1]["all_queries"]["mrr"] == 0
    assert runs[2]["all_queries"]["recall@50"] == 0
    assert runs[2]["all_queries"]["recall@100"] == 1
    assert runs[2]["all_queries"]["mrr"] == 1 / 51


def test_failed_queries_contribute_zero_and_empty_is_success() -> None:
    queries = [
        {"id": name, "query": name, "relevant_doc_ids": ["a"]} for name in ("hit", "miss", "error")
    ]

    def retrieve(text: str, limit: int) -> list[str]:
        if text == "error":
            raise sqlite3.OperationalError("unavailable")
        return ["a"] if text == "hit" else []

    run = comparison._evaluate(queries, {"a"}, retrieve, 20)
    assert run["failures"] == {"error": "OperationalError"}
    assert (run["n_queries"], run["n_scored"], run["n_errors"], run["n_zero_results"]) == (
        3,
        2,
        1,
        1,
    )
    assert run["all_queries"]["mrr"] == 1 / 3
    assert run["successful_queries"]["mrr"] == 0.5
    failed = comparison._evaluate(queries[-1:], {"a"}, retrieve, 50)
    assert failed["successful_queries"] is None
    assert set(failed["all_queries"].values()) == {0.0}


@pytest.mark.parametrize("hits", [["a", "a"], ["outside"]])
def test_invalid_evidence_aborts(hits: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    queries = [{"id": "q", "query": "x", "relevant_doc_ids": ["a"]}]
    with pytest.raises(harness.InvalidRankingError):
        comparison._evaluate(queries, {"a"}, lambda *_: hits, 20)
    monkeypatch.setattr(harness, "ndcg_at_k", lambda *_: float("nan"))
    with pytest.raises(harness.InvalidRankingError):
        comparison._evaluate(queries, {"a"}, lambda *_: ["a"], 20)


def test_archived_baseline_must_reproduce(corpus: tuple[Path, Path]) -> None:
    repo, root = corpus
    path = root / "runs/inferbound-v10/result.json"
    archived = json.loads(path.read_text())
    archived["arms_ran"]["lexical"]["metrics"]["depths"]["50"]["mrr"] = 0.25
    path.write_text(json.dumps(archived))
    with pytest.raises(harness.FrozenEvalError, match="path control"):
        comparison.run_comparison(repo, root)
