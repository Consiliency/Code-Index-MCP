"""Exploratory offline lexical comparison. This is neither the installed dispatcher nor a gate.

Run from a source checkout with python -m mcp_server.benchmarks.lexical_comparison.
The frozen Git objects must already be available locally. Only JSON goes to stdout.
"""

import argparse
import glob
import io
import itertools
import json
import math
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from . import lexical_baseline
from . import retrieval_eval_harness as harness

ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = ROOT / "benchmarks/retrieval_eval"
_IDENTIFIER = re.compile(r"\b[^\W\d]\w*")
_QUALIFIED = re.compile(r"\b[^\W\d]\w*(?:(?:\.|::|->)[^\W\d]\w*)+")
Ranker = Callable[[str, int], list[str]]


def _git(repo: Path, *args: str, data: bytes = b"") -> bytes:
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            input=data,
            capture_output=True,
            check=True,
            env=env,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise harness.FrozenEvalError(f"Local corpus unavailable in {repo}: {exc}") from exc


def _inventory(repo: Path, frozen: harness.FrozenEval) -> tuple[str, dict[str, bytes]]:
    manifest = frozen.corpus_manifest
    commit = manifest["commit"]
    if (
        not re.fullmatch(r"[0-9a-f]{40}", commit)
        or _git(repo, "cat-file", "-t", commit) != b"commit\n"
    ):
        raise harness.FrozenEvalError(f"Expected an exact Git commit: {commit}")
    tree = _git(repo, "rev-parse", "--verify", f"{commit}^{{tree}}").decode().strip()
    patterns = [
        re.compile(glob.translate(g, recursive=True, include_hidden=True, seps="/"))
        for g in manifest["included_globs"]
    ]
    blobs = {}
    for entry in _git(repo, "ls-tree", "-rz", tree).removesuffix(b"\0").split(b"\0"):
        header, name = entry.split(b"\t", 1)
        path = name.decode()
        if any(rx.fullmatch(path) for rx in patterns):
            mode, kind, oid = header.split()
            if kind != b"blob" or mode not in (b"100644", b"100755") or path in blobs:
                raise harness.FrozenEvalError(f"Invalid corpus entry: {path}")
            blobs[path] = oid
    paths = sorted(blobs)
    if (
        len(paths) != manifest["doc_count"]
        or lexical_baseline.corpus_path_digest(paths) != frozen.corpus_sha256
    ):
        raise harness.FrozenEvalError(f"Corpus count or path digest mismatch at {commit}")
    return tree, {path: blobs[path] for path in paths}


def _sources(repo: Path, blobs: dict[str, bytes]) -> Iterator[tuple[str, str]]:
    # Read by object ID in modest batches. No checkout, textconv or path parsing.
    for batch in itertools.batched(blobs.items(), 32):
        request = b"".join(oid + b"\n" for _, oid in batch)
        stream = io.BytesIO(_git(repo, "cat-file", "--batch", data=request))
        for path, oid in batch:
            header = stream.readline().split()
            if len(header) != 3 or header[:2] != [oid, b"blob"]:
                raise harness.FrozenEvalError(f"Missing or wrong Git blob for {path}")
            source = stream.read(int(header[2]))
            if stream.read(1) != b"\n":
                raise harness.FrozenEvalError(f"Truncated Git blob for {path}")
            yield path, source.decode("utf-8", errors="replace")
        if stream.read(1):
            raise harness.FrozenEvalError("Unexpected Git batch output")


def _spellings(pattern: re.Pattern[str], text: str) -> Iterator[str]:
    # A reversible single token keeps punctuation significant under unicode61.
    for match in pattern.finditer(text):
        yield match.group().casefold().encode().hex()


def _index(db: sqlite3.Connection, sources: Iterator[tuple[str, str]]) -> None:
    # Contentless indexes share row IDs in ascending, exact Git path order.
    db.execute("CREATE VIRTUAL TABLE body USING fts5(source, content='')")
    db.execute(
        "CREATE VIRTUAL TABLE fielded USING fts5(path, intact, parts, qualified, source, content='')"
    )
    for rowid, (path, source) in enumerate(sources, 1):
        db.execute("INSERT INTO body(rowid, source) VALUES (?, ?)", (rowid, source))
        db.execute(
            "INSERT INTO fielded(rowid, path, intact, parts, qualified, source) VALUES (?,?,?,?,?,?)",
            (
                rowid,
                " ".join(lexical_baseline.tokenize(path)),
                " ".join(_spellings(_IDENTIFIER, source)),
                " ".join(lexical_baseline.tokenize(source)),
                " ".join(_spellings(_QUALIFIED, source)),
                source,
            ),
        )
    db.commit()


def _fts(db: sqlite3.Connection, paths: list[str], table: str) -> Ranker:
    def rank(text: str, limit: int) -> list[str]:
        # Only alphanumeric driver tokens and hex spellings enter MATCH.
        terms = dict.fromkeys(lexical_baseline.tokenize(text))
        if table == "body":
            clauses = [f'"{term}"' for term in terms]
        else:
            clauses = [f'{{path parts source}} : "{term}"' for term in terms]
            for field, pattern in (("intact", _IDENTIFIER), ("qualified", _QUALIFIED)):
                clauses.extend(
                    f'{field} : "{term}"' for term in dict.fromkeys(_spellings(pattern, text))
                )
        if not clauses:
            return []
        rows = db.execute(
            f"SELECT rowid, bm25({table}) AS score FROM {table} WHERE {table} MATCH ? "
            "ORDER BY score ASC, rowid ASC LIMIT ?",
            (" OR ".join(clauses), limit),
        )
        hits = []
        for rowid, score in rows:
            if not 1 <= rowid <= len(paths) or score is None or not math.isfinite(score):
                raise harness.InvalidRankingError("Invalid FTS row ID or score")
            hits.append(paths[rowid - 1])
        return hits

    return rank


def _evaluate(
    queries: list[dict[str, Any]], eligible: set[str], rank: Ranker, budget: int | None
) -> dict[str, Any]:
    limit = budget if budget is not None else len(eligible)
    rows, failures = {}, {}
    for query in queries:
        qid = query["id"]
        try:
            hits = rank(query["query"], limit)
        except harness.InvalidRankingError:
            raise
        except Exception as exc:
            failures[qid] = type(exc).__name__
            continue
        if len(hits) > limit or any(path not in eligible for path in hits):
            raise harness.InvalidRankingError(f"Invalid corpus ID or over-budget ranking for {qid}")
        relevant = dict.fromkeys(query["relevant_doc_ids"], 1.0)
        scores = {
            "ndcg@10": harness.ndcg_at_k(hits, relevant, 10),
            "mrr": harness.reciprocal_rank(hits, relevant),
        }
        if budget is not None:
            scores[f"recall@{budget}"] = harness.recall_at_k(hits, relevant, budget)
        if budget is None or budget >= 50:
            scores["recall@50"] = harness.recall_at_k(hits, relevant, 50)
        if not all(0 <= value <= 1 for value in scores.values()):
            raise harness.InvalidRankingError(f"Invalid normalized metric for {qid}")
        rows[qid] = {"returned": len(hits), "scores": scores}

    keys = ["ndcg@10", "mrr", f"recall@{budget or 50}"]
    if budget and budget > 50:
        keys.append("recall@50")
    totals = {k: math.fsum(row["scores"][k] for row in rows.values()) for k in keys}
    return {
        "budget": budget,
        "recall@50_truncated_by_budget": budget is not None and budget < 50,
        "n_queries": len(queries),
        "n_scored": len(rows),
        "n_errors": len(failures),
        "n_zero_results": sum(row["returned"] == 0 for row in rows.values()),
        "n_returned_under_50": sum(row["returned"] < 50 for row in rows.values()),
        "all_queries": {k: v / len(queries) for k, v in totals.items()},
        "successful_queries": {k: v / len(rows) for k, v in totals.items()} if rows else None,
        "failures": failures,
        "queries": rows,
    }


def run_comparison(repo: Path = ROOT, eval_dir: Path = EVAL_DIR) -> dict[str, Any]:
    """Run only the frozen main split and return a deterministic JSON-ready report."""
    frozen = harness.load_frozen_eval(eval_dir)
    queries = [q for q in frozen.queries if frozen.query_split(q) == harness.SPLIT_MAIN]
    ids = [q["id"] for q in queries]
    harness.assert_no_holdout(ids, frozen.holdout_ids)
    if not ids or len(ids) != len(set(ids)):
        raise harness.FrozenEvalError("Expected unique, nonempty main split")
    archive = json.loads((eval_dir / "runs/inferbound-v10/result.json").read_text())
    commit = frozen.corpus_manifest["commit"]
    if (
        archive["corpus_commit"] != commit
        or archive["bound_checksums"] != frozen.checksums()
        or archive["n_queries_main"] != len(ids)
    ):
        raise harness.FrozenEvalError("Frozen inputs disagree with archived path control")
    tree, blobs = _inventory(repo, frozen)
    paths = list(blobs)
    eligible = set(paths)
    for q in queries:
        gold = q["relevant_doc_ids"]
        negatives = q.get("hard_negative_doc_ids", [])
        if not gold or not eligible.issuperset(gold + negatives) or len(set(gold)) != len(gold):
            raise harness.FrozenEvalError(f"Invalid corpus labels for {q['id']}")

    ranker = lexical_baseline.BM25PathRanker(paths)

    def paths_only(text: str, limit: int) -> list[str]:
        return ranker.rank(text)[:limit]

    replay = _evaluate(queries, eligible, paths_only, None)
    archived = archive["arms_ran"]["lexical"]["metrics"]["depths"]["50"]
    if replay["n_errors"] or any(
        not math.isclose(archived[k], v, rel_tol=0, abs_tol=1e-12)
        for k, v in replay["all_queries"].items()
    ):
        raise harness.FrozenEvalError("Archived path control did not reproduce")
    with closing(sqlite3.connect(":memory:")) as db:
        _index(db, _sources(repo, blobs))
        arms = {
            "paths": paths_only,
            "body": _fts(db, paths, "body"),
            "fielded": _fts(db, paths, "fielded"),
        }
        results = {
            arm: {str(k): _evaluate(queries, eligible, rank, k) for k in harness.DEPTHS}
            for arm, rank in arms.items()
        }
    return {
        "scope": "Exploratory offline lexical comparison, not the installed dispatcher or a gate",
        "split": harness.SPLIT_MAIN,
        "checksums": frozen.checksums(),
        "corpus_commit": commit,
        "corpus_tree": tree,
        "corpus_doc_count": len(paths),
        "sqlite_version": sqlite3.sqlite_version,
        "tie_break": "ascending exact Git path",
        "archived_path_metrics": {k: archived[k] for k in replay["all_queries"]},
        "unbounded_path_replay": replay,
        "arms": results,
    }


def main() -> None:
    """Write the report to stdout without touching benchmark artifacts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo", type=Path, default=ROOT, help="Local Git repository with frozen objects"
    )
    args = parser.parse_args()
    try:
        report = run_comparison(args.repo, args.repo / "benchmarks/retrieval_eval")
    except (harness.FrozenEvalError, harness.InvalidRankingError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, allow_nan=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
