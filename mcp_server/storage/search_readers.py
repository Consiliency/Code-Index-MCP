"""Read-only search over a published generation, shared across transports."""

import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, List

from ..client_types import SearchRequestError
from .sqlite_store import SQLiteStore


def legacy_symbol_table_missing(store: SQLiteStore, error: sqlite3.OperationalError) -> bool:
    """Only a legacy BM25-only database can legitimately lack the symbol table."""
    if "no such table: symbols" not in str(error):
        return False
    with store._get_connection() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE name IN ('bm25_content', 'schema_version')"
            )
        }
    return tables == {"bm25_content"}


def lexical_terms(query: str) -> List[str]:
    """Extract code terms for chunk selection, rejecting tokenless FTS queries."""
    terms = [word for word in re.findall(r"\w+", query) if word.strip("_")]
    if not terms or "\x00" in query:
        raise SearchRequestError("unsupported_query", "Include a searchable word or identifier.")
    # Prefer chunks with the original spelling (e.g. C++) over a chunk
    # containing just one token from it (e.g. the letter c).
    terms.extend(word for word in query.split() if re.search(r"[^\W_]", word))
    return list(dict.fromkeys(terms))


def literal_terms(query: str) -> List[str]:
    """Escape FTS syntax without turning a literal query into an operator."""
    return [
        '"' + word.replace('"', '""') + '"' for word in query.split() if re.search(r"[^\W_]", word)
    ]


def lexical_rows(
    store: SQLiteStore, query: str, limit: int, *, expand: bool = False
) -> List[Dict[str, Any]]:
    """Quote each whitespace-delimited term so code punctuation is never FTS syntax."""
    terms = literal_terms(query)
    literal = " ".join(terms)
    for table in ("bm25_content", "fts_code"):
        try:
            rows = store.search_bm25(literal, table=table, limit=limit)
            if expand and len(terms) > 1 and len(rows) < limit:
                extra = store.search_bm25(" OR ".join(terms), table=table, limit=limit)
                seen = {row.get("filepath") or row.get("file_path") for row in rows}
                for row in extra:
                    path = row.get("filepath") or row.get("file_path")
                    if path not in seen:
                        rows.append(row)
                        seen.add(path)
        except sqlite3.OperationalError as exc:
            if table == "bm25_content" and "no such table: bm25_content" in str(exc):
                continue
            raise
        if rows:
            return rows
    # search_bm25 treats a missing table as empty. A store without either
    # index has not executed a successful query.
    if isinstance(store, SQLiteStore):
        with store._get_connection() as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name IN ('bm25_content', 'fts_code')"
            ).fetchone():
                raise RuntimeError("No lexical search index available")
    return []


def lexical_candidate(store: SQLiteStore, row: Dict[str, Any], words: List[str]) -> Dict[str, Any]:
    """Select a chunk once and keep the exact body private until reranking."""
    file_id = row.get("file_id")
    # Legacy string references are paths, even if they contain only digits.
    chunk = store.find_best_chunk_for_file(file_id, words) if isinstance(file_id, int) else None
    body = chunk.get("content") if chunk else None
    folded = (body or "").casefold()
    if body and not any(word.casefold() in folded for word in words):
        # The store returns the first chunk on a zero-score tie.
        chunk = body = None
    content = row.get("content") or ""
    snippet = row.get("snippet") or content[:1000]
    line = chunk["line_start"] if chunk else row.get("line")
    if line is None and content and row.get("snippet"):
        # File-level FTS has no stored position. Locate its first highlighted
        # term in the stored body, without reading a potentially different file.
        excerpt = snippet.removeprefix("...").removesuffix("...")
        prefix, marker, _ = excerpt.partition("<mark>")
        if marker:
            position = content.find(excerpt.replace("<mark>", "").replace("</mark>", ""))
            if position >= 0:
                line = 1 + content.count("\n", 0, position + len(prefix))
    return {
        "file": row.get("filepath") or row.get("file_path", ""),
        "line": line,
        "line_end": chunk["line_end"] if chunk else row.get("line_end"),
        "symbol": chunk.get("symbol") if chunk else None,
        "snippet": snippet,
        "score": row.get("score", 0.0),
        "language": row.get("language") or "unknown",
        "_rerank_doc": body or snippet,
    }


@dataclass(frozen=True)
class GenerationBM25:
    """Query the FTS table already populated by the stage writer."""

    storage: SQLiteStore

    def search(self, query: str, limit: int = 20, **filters: Any) -> List[Dict[str, Any]]:
        """Select matching files before hydrating their spans."""
        words = lexical_terms(query)
        language = filters.get("language")
        path = filters.get("file_filter")
        rows = self.storage.search_bm25(
            " ".join(literal_terms(query)),
            limit=limit,
            languages=[language] if language else None,
            file_like=f"%{path}%" if path else None,
        )
        hits = []
        for row in rows:
            item = lexical_candidate(self.storage, row, words)
            item.pop("_rerank_doc")
            item["filepath"] = item["file"]
            hits.append(item)
        return hits


@dataclass(frozen=True)
class GenerationFuzzy:
    """Merge symbol and file trigrams by the actual indexed path."""

    storage: SQLiteStore

    def search(self, query: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Prefer the most similar hit and retain symbol locations on ties."""
        candidates: Dict[str, Dict[str, Any]] = {}
        for row in self.storage.search_symbols_fuzzy(query, limit):
            path = row.get("file_path")
            if path and path not in candidates:
                candidates[path] = {
                    "file": path,
                    "score": row.get("score", 0),
                    "line": row.get("line_start", 1),
                    "snippet": row.get("name", ""),
                    "language": row.get("language") or "unknown",
                }
        for row in self.storage.search_files_fuzzy(query, limit):
            path = row.get("indexed_path") or row.get("file_path")
            if path and (path not in candidates or row.get("score", 0) > candidates[path]["score"]):
                candidates[path] = {
                    "file": path,
                    "score": row.get("score", 0),
                    "line": 1,
                    "snippet": "",
                    "language": "unknown",
                }
        return sorted(candidates.values(), key=lambda hit: hit["score"], reverse=True)[:limit]
