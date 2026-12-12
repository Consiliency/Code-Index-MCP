"""Simple dispatcher that bypasses plugin system for direct BM25 search."""

import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from ..client_types import SearchRequestError, validate_search_mode
from ..core.errors import record_handled_error
from ..core.repo_context import RepoContext
from ..graph import GraphCutResult
from ..plugin_base import IPlugin, SearchResult, SymbolDef
from ..storage.sqlite_store import SQLiteStore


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


def lexical_rows(
    store: SQLiteStore, query: str, limit: int, *, expand: bool = False
) -> List[Dict[str, Any]]:
    """Quote each whitespace-delimited term so code punctuation is never FTS syntax."""
    terms = [
        '"' + word.replace('"', '""') + '"' for word in query.split() if re.search(r"[^\W_]", word)
    ]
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


class SimpleDispatcher:
    """Read-only dispatcher supporting only unfiltered lexical BM25 search.

    Conforms to the query subset of DispatcherProtocol: search, health_check,
    get_statistics, plugins, supported_languages. Graph, mutation, and cross-repo
    methods raise NotImplementedError.
    """

    def __init__(self) -> None:
        self._search_count = 0
        self._total_results = 0

    # ------------------------------------------------------------------
    # Process-global accessors (no ctx)
    # ------------------------------------------------------------------

    def plugins(self) -> List[IPlugin]:
        return []

    def supported_languages(self) -> List[str]:
        return []

    # ------------------------------------------------------------------
    # Per-repo query methods
    # ------------------------------------------------------------------

    def lookup(self, ctx: RepoContext, symbol: str, limit: int = 20) -> Optional[SymbolDef]:
        if not ctx.sqlite_store:
            return None
        try:
            rows = ctx.sqlite_store.get_symbol(symbol)
        except sqlite3.OperationalError as exc:
            if legacy_symbol_table_missing(ctx.sqlite_store, exc):
                return None
            raise
        if rows:
            row = rows[0]
            return {
                "symbol": row.get("name", symbol),
                "kind": row.get("kind", "symbol"),
                "language": "unknown",
                "signature": row.get("signature", ""),
                "doc": row.get("documentation"),
                "defined_in": row.get("file_path", ""),
                "line": row.get("line_start", 1),
                "span": (0, len(symbol)),
            }
        return None

    def search(
        self,
        ctx: RepoContext,
        query: str,
        semantic: bool = False,
        fuzzy: bool = False,
        limit: int = 10,
        source_type: Optional[str] = None,
        friction_categories: Optional[List[str]] = None,
        history_labels: Optional[List[str]] = None,
        history_repos: Optional[List[str]] = None,
        include_source_metadata: bool = False,
    ) -> Iterable[SearchResult]:
        """Return normalized lexical hits or explicitly refuse unsupported options."""
        filtered = bool(source_type or friction_categories or history_labels or history_repos)
        validate_search_mode(semantic=semantic, fuzzy=fuzzy, filtered=filtered)
        if semantic or fuzzy:
            raise SearchRequestError(
                "unsupported_search_mode", "SimpleDispatcher supports only lexical search."
            )
        if filtered or include_source_metadata:
            raise SearchRequestError(
                "unsupported_search_filters",
                "Use EnhancedDispatcher for source metadata and filters.",
            )
        if not ctx.sqlite_store:
            raise RuntimeError("No SQLite store available for search")

        self._search_count += 1
        words = lexical_terms(query)
        for row in lexical_rows(ctx.sqlite_store, query, limit):
            item = lexical_candidate(ctx.sqlite_store, row, words)
            item.pop("_rerank_doc")
            self._total_results += 1
            yield item

    def search_documentation(
        self,
        ctx: RepoContext,
        topic: str,
        doc_types: Optional[List[str]] = None,
        limit: int = 20,
    ) -> Iterable[SearchResult]:
        yield from self.search(ctx, topic, limit=limit)

    def get_plugins_for_file(self, ctx: RepoContext, path: Path) -> List[Tuple[IPlugin, float]]:
        return []

    # ------------------------------------------------------------------
    # Per-repo mutation methods — not supported in SimpleDispatcher
    # ------------------------------------------------------------------

    def index_file(self, ctx: RepoContext, path: Path, do_semantic: bool = True) -> None:
        raise NotImplementedError("SimpleDispatcher does not support index_file")

    def index_directory(
        self, ctx: RepoContext, directory: Path, recursive: bool = True
    ) -> Dict[str, int]:
        raise NotImplementedError("SimpleDispatcher does not support index_directory")

    def remove_file(self, ctx: RepoContext, path: Union[Path, str]) -> None:
        raise NotImplementedError("SimpleDispatcher does not support remove_file")

    def move_file(
        self,
        ctx: RepoContext,
        old_path: Union[Path, str],
        new_path: Union[Path, str],
        content_hash: Optional[str] = None,
    ) -> None:
        raise NotImplementedError("SimpleDispatcher does not support move_file")

    # ------------------------------------------------------------------
    # Per-repo graph methods — not supported in SimpleDispatcher
    # ------------------------------------------------------------------

    def graph_search(
        self,
        ctx: RepoContext,
        query: str,
        expansion_radius: int = 1,
        max_context_nodes: int = 50,
        semantic: bool = False,
        limit: int = 20,
    ) -> Iterable[SearchResult]:
        raise NotImplementedError("SimpleDispatcher does not support graph_search")

    def get_context_for_symbols(
        self,
        ctx: RepoContext,
        symbols: List[str],
        radius: int = 2,
        budget: int = 200,
        weights: Optional[Dict[str, float]] = None,
    ) -> Optional[GraphCutResult]:
        raise NotImplementedError("SimpleDispatcher does not support get_context_for_symbols")

    def find_symbol_dependencies(
        self, ctx: RepoContext, symbol: str, max_depth: int = 3
    ) -> List[Dict[str, Any]]:
        raise NotImplementedError("SimpleDispatcher does not support find_symbol_dependencies")

    def find_symbol_dependents(
        self, ctx: RepoContext, symbol: str, max_depth: int = 3
    ) -> List[Dict[str, Any]]:
        raise NotImplementedError("SimpleDispatcher does not support find_symbol_dependents")

    def get_code_hotspots(self, ctx: RepoContext, top_n: int = 10) -> List[Dict[str, Any]]:
        raise NotImplementedError("SimpleDispatcher does not support get_code_hotspots")

    # ------------------------------------------------------------------
    # Per-repo meta
    # ------------------------------------------------------------------

    def get_statistics(self, ctx: RepoContext) -> Dict[str, Any]:
        return {
            "search_count": self._search_count,
            "total_results": self._total_results,
            "store_connected": ctx.sqlite_store is not None,
            "search_method": "BM25 (direct)",
        }

    def health_check(self, ctx: RepoContext) -> Dict[str, Any]:
        health: Dict[str, Any] = {
            "status": "healthy",
            "sqlite_store": False,
            "search_available": False,
        }

        if ctx.sqlite_store:
            health["sqlite_store"] = True
            try:
                _ = list(self.search(ctx, "test", limit=1))
                health["search_available"] = True
            except Exception as exc:
                record_handled_error(__name__, exc)
                health["status"] = "degraded"
        else:
            health["status"] = "unhealthy"

        return health

    # ------------------------------------------------------------------
    # Cross-repo — not supported in SimpleDispatcher
    # ------------------------------------------------------------------

    async def cross_repo_symbol_search(
        self,
        contexts: List[RepoContext],
        symbol: str,
        languages: Optional[List[str]] = None,
        max_repositories: int = 10,
    ) -> Dict[str, Any]:
        raise NotImplementedError("SimpleDispatcher does not support cross_repo_symbol_search")

    async def cross_repo_code_search(
        self,
        contexts: List[RepoContext],
        query: str,
        languages: Optional[List[str]] = None,
        semantic: bool = False,
        max_repositories: int = 10,
    ) -> Dict[str, Any]:
        raise NotImplementedError("SimpleDispatcher does not support cross_repo_code_search")

    async def get_cross_repo_statistics(self, contexts: List[RepoContext]) -> Dict[str, Any]:
        raise NotImplementedError("SimpleDispatcher does not support get_cross_repo_statistics")


def create_simple_dispatcher(db_path: str) -> SimpleDispatcher:
    """Create a simple dispatcher (db_path is ignored; ctx passed per-call)."""
    return SimpleDispatcher()
