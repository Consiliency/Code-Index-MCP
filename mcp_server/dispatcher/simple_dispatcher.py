"""Simple dispatcher that bypasses plugin system for direct BM25 search."""

import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from ..client_types import SearchRequestError, validate_search_mode
from ..core.errors import record_handled_error
from ..core.repo_context import RepoContext
from ..graph import GraphCutResult
from ..indexing.decision_policy import Role
from ..plugin_base import IPlugin, SearchResult, SymbolDef
from ..security.path_allowlist import may_show, shown_hits
from ..storage.search_readers import (
    legacy_symbol_table_missing,
    lexical_candidate,
    lexical_path,
    lexical_rows,
    lexical_terms,
)
from .protocol import RoleRequest

REINDEX_UNSUPPORTED = (
    "With MCP_USE_SIMPLE_DISPATCHER=true, indexes are only read. "
    "Run `mcp-index repository sync` in the repository to update its index."
)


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
            rows = [
                row
                for row in ctx.sqlite_store.get_symbol(symbol)
                if may_show(row.get("file_path"), getattr(ctx, "workspace_root", None))
            ]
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
        role: Role | None = None,
        role_request: RoleRequest | None = None,
    ) -> Iterable[SearchResult]:
        """Return normalized lexical hits or explicitly refuse unsupported options."""
        if role is not None and role_request is not None:
            role_request.skip("unsupported_role")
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
        rows = shown_hits(
            lambda n: lexical_rows(ctx.sqlite_store, query, n),
            limit,
            getattr(ctx, "workspace_root", None),
            lexical_path,
        )
        for row in rows:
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
