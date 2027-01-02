"""Enhanced dispatcher with dynamic plugin loading via PluginFactory."""

import ast
import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, Union, cast

from pydantic_core import to_jsonable_python

from ..artifacts.semantic_profiles import mismatch_advice
from ..client_types import SearchRequestError, validate_search_mode
from ..config.env_vars import (
    get_semantic_stage_timeout_seconds,
    get_semantic_summary_pass_budget,
)
from ..config.settings import (
    DecisionMode,
    loggable_failure,
    own_refusal,
    reload_settings,
    resolve_inference_policy,
    role_decision_mode,
    summaries_off_reason,
    summary_call_limit_hint,
)
from ..core.errors import IndexingError, TransientArtifactError, record_handled_error
from ..core.ignore_patterns import EXCLUDED_DIR_PARTS as _INDEX_EXCLUDED_DIRS
from ..core.ignore_patterns import build_walker_filter
from ..core.parse_failures import (
    CHUNK_FAILURE_KEY,
    DECLARED_NAMES_KEY,
    DECLARED_NAMES_LANGUAGES,
    MISSING_GRAMMAR_KEY,
    PARSE_FAILURE_KEY,
    SECONDARY_KEY,
    WHOLE_NAMES_KEY,
    chunking_failure_reason,
    parse_failure_reason,
)
from ..core.redaction import redact_secrets
from ..core.repo_context import RepoContext, index_generation_key
from ..graph import (
    CHUNKER_AVAILABLE,
    ContextSelector,
    GraphAnalyzer,
    GraphCutResult,
    GraphNode,
    XRefAdapter,
)
from ..indexer.reranker import ROLE_PREFIX_LIMIT, RoleRanking
from ..indexer.reranker import SearchResult as RankedHit
from ..indexer.reranker import run_role_read
from ..indexing.admission import exact_bounded_reason
from ..indexing.admission import index_admission_reason as _index_admission_reason
from ..indexing.admission import is_plugin_admission_reason
from ..indexing.admission import plugin_admission_reason as _plugin_admission_reason
from ..indexing.decision_policy import Role, RoleFixture
from ..indexing.lock_registry import begin_semantic_work
from ..indexing.source_metadata import extract_matching_source_metadata
from ..indexing.summary_decisions import Predecessor, SummaryWork, capture_predecessor, generation
from ..plugin_base import IPlugin, SearchResult, SymbolDef
from ..plugins.generic_treesitter_plugin import GenericTreeSitterPlugin
from ..plugins.language_registry import (
    LANGUAGE_CONFIGS,
    get_language_by_extension,
)
from ..plugins.plugin_factory import PluginFactory, PluginUnavailableError
from ..plugins.plugin_set_registry import PluginSetRegistry
from ..plugins.sandboxed_plugin import SandboxedPlugin
from ..security.path_allowlist import (
    MAX_CANDIDATES,
    configured_roots,
    hit_path,
    may_show,
    shown_hits,
)
from ..storage.multi_repo_manager import MultiRepositoryManager
from ..storage.search_readers import (
    GenerationFuzzy,
    legacy_symbol_table_missing,
    lexical_candidate,
    lexical_path,
    lexical_rows,
    lexical_terms,
    shown_points,
)
from ..storage.sqlite_store import (
    SOURCE_CHUNKS,
    SQLiteStore,
    _merge_chunk_source_metadata,
    assert_chunk_scheme_readable,
    classify_sqlite_storage_failure,
    matches_symbol_name,
)
from ..storage.store_registry import StoreRegistry
from ..storage.two_phase import TwoPhaseCommitError, two_phase_commit
from ..utils.query_model_use import note_model_call
from ..utils.semantic_indexer import SemanticIndexer
from ..utils.semantic_indexer_registry import SemanticIndexerRegistry
from .cross_repo_coordinator import (
    CrossRepositorySearchCoordinator,
    SearchScope,
)
from .fallback import run_gated_fallback
from .plugin_router import FileTypeMatcher, PluginCapability, PluginRouter
from .protocol import RoleRequest
from .query_intent import QueryIntent
from .query_intent import classify as classify_query_intent
from .result_aggregator import (
    AggregatedResult,
    RankingCriteria,
    ResultAggregator,
)

logger = logging.getLogger(__name__)
_semantic_borrower = ContextVar("dispatcher_semantic_borrower", default=None)
_incremental_admission: ContextVar[tuple[RepoContext, str] | None] = ContextVar(
    "incremental_admission", default=None
)


@contextmanager
def _incremental_mutation(ctx: RepoContext, admitted: str | None) -> Iterator[None]:
    """Carry the caller's original generation through the direct dispatcher mutation."""
    token = _incremental_admission.set((ctx, admitted) if admitted and not ctx.staging else None)
    try:
        yield
    finally:
        _incremental_admission.reset(token)


def _incremental_generation(ctx: RepoContext) -> str | None:
    scope = _incremental_admission.get()
    return scope[1] if scope and scope[0] is ctx else None


def _semantic_operation(method):
    """Keep nested operations and lazy iterators inside one generation lease."""
    if inspect.isgeneratorfunction(method):

        @wraps(method)
        def generate(self, ctx, *args, **kwargs):
            with self._semantic_lease(ctx):
                yield from method(self, ctx, *args, **kwargs)

        return generate

    @wraps(method)
    def call(self, ctx, *args, **kwargs):
        with self._semantic_lease(ctx):
            return method(self, ctx, *args, **kwargs)

    return call


class SemanticSearchFailure(RuntimeError):
    """Raised when a semantic-only query cannot safely produce semantic output."""

    def __init__(
        self,
        message: str,
        *,
        profile_id: Optional[str] = None,
        collection_name: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.profile_id = profile_id
        self.collection_name = collection_name


class SemanticMutationIncomplete(RuntimeError):
    """A file's text rows were stored, but its required semantic work was not."""


class FileMutationFailed(RuntimeError):
    """A file could not be indexed; the message is as private as a per-file error."""


class IndexResultStatus(str, Enum):
    INDEXED = "indexed"
    DELETED = "deleted"
    MOVED = "moved"
    SKIPPED_UNCHANGED = "skipped_unchanged"
    SKIPPED_TOCTOU = "skipped_toctou"
    NOT_FOUND = "not_found"
    ERROR = "error"


def _deletion_collection(ctx: RepoContext, sem: SemanticIndexer) -> str | None:
    """A registered generation cannot authorize cleanup of another collection."""
    if not getattr(getattr(ctx, "registry_entry", None), "index_generation", None):
        return None  # Standalone stores retain their existing multi-profile drain.
    collection = getattr(sem, "collection", None)
    if not isinstance(collection, str) or not collection:
        raise RuntimeError("Missing semantic collection for this generation")
    return collection


@dataclass
class IndexResult:
    status: IndexResultStatus
    path: Path
    observed_hash: str | None
    actual_hash: str | None
    error: str | None = None
    semantic: Optional[Dict[str, Any]] = None
    #: Registry language of a ``grammar_unavailable`` failure (#117).
    language: str | None = None
    bounded_path_reason: str | None = None


#: Prefix of the mutation error the indexer reports for a file no plugin stores.
NO_PLUGIN_ERROR_PREFIX = "No plugin for "

#: Prefix of the mutation error for a file whose grammar cannot load offline.
GRAMMAR_UNAVAILABLE_ERROR_PREFIX = "grammar_unavailable:"


def is_grammar_unavailable_result(mutation: IndexResult) -> bool:
    """Return True when the file failed only because its grammar is unavailable."""
    return (
        mutation.status == IndexResultStatus.ERROR
        and bool(mutation.error)
        and str(mutation.error).startswith(GRAMMAR_UNAVAILABLE_ERROR_PREFIX)
    )


_NOT_ADMITTED_ERROR = re.compile(r"^No plugin for .* \((?P<reason>[a-z_]+)\)$", re.DOTALL)


def not_admitted_error(path: Union[str, Path], reason: str) -> str:
    """Error text for a file the shared admission predicate rejected."""
    return f"{NO_PLUGIN_ERROR_PREFIX}{path} ({reason})"


def is_unsupported_file_result(mutation: IndexResult) -> bool:
    """Return True only when the shared admission predicate rejected the file.

    Such files are ignored, not failed, by the full walk and by incremental
    sync (Consiliency/Code-Index-MCP#111). A ``No plugin for`` result for a file
    the predicate admitted (for example a plugin worker that failed to start)
    is a real failure and keeps the previous generation.
    """
    if mutation.status != IndexResultStatus.ERROR or not mutation.error:
        return False
    match = _NOT_ADMITTED_ERROR.match(mutation.error)
    return bool(match) and is_plugin_admission_reason(match.group("reason"))


@dataclass
class _GraphState:
    analyzer: Optional[GraphAnalyzer] = None
    selector: Optional[ContextSelector] = None
    nodes: List[GraphNode] = None  # type: ignore[assignment]
    edges: List[Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.nodes is None:
            self.nodes = []
        if self.edges is None:
            self.edges = []


# Language plugins are always built with plugin-level semantic search off. The
# dispatcher's generation-scoped indexer (SemanticIndexerRegistry, ``ci__``
# collections) is the only semantic path; the plugin path reads legacy
# ``code-embeddings-<lang>`` collections with the legacy profile (#121).
_PLUGIN_LEVEL_SEMANTIC = False

# Directly injected workers can expose a shorter name or a shared implementation.
_LEGACY_PLUGIN_NAMES = {
    "javascript": "js",
    "c_sharp": "csharp",
    "html": "html_css",
    "css": "html_css",
}


def _get_profile_collection_name(profile: Any, fallback: str) -> str:
    """Return the configured collection name for a semantic profile."""
    build_metadata = getattr(profile, "build_metadata", None) or {}
    collection_name = build_metadata.get("collection_name")
    if isinstance(collection_name, str) and collection_name.strip():
        return collection_name.strip()
    return fallback


def _get_lexical_timeout_seconds() -> float:
    raw = os.getenv("MCP_INDEX_LEXICAL_TIMEOUT_SECONDS", "20")
    try:
        return max(float(raw), 1.0)
    except ValueError:
        return 20.0


#: Default per-request timeout (seconds) for the endpoint reranker transport so a
#: hung transport can never block the search path forever.
_DEFAULT_RERANK_TIMEOUT_S = 30.0


def _get_endpoint_rerank_timeout_seconds() -> float:
    """Return the endpoint reranker timeout from ``MCP_RERANK_TIMEOUT_S``.

    Falls back to :data:`_DEFAULT_RERANK_TIMEOUT_S` (30s) on an unset or
    unparseable value; clamps to a >=1s floor.
    """
    raw = os.getenv("MCP_RERANK_TIMEOUT_S")
    if raw is None:
        return _DEFAULT_RERANK_TIMEOUT_S
    try:
        return max(float(raw), 1.0)
    except ValueError, TypeError:
        return _DEFAULT_RERANK_TIMEOUT_S


#: Reranker types that route source-code text to a third-party commercial API and
#: therefore require the active deployment profile to permit commercial egress.
_COMMERCIAL_RERANKER_TYPES = frozenset({"voyage", "cohere"})


def _active_profile_permits_commercial() -> bool:
    """Return ``True`` only when the active deployment profile permits commercial
    (source-code egress) inference.

    Fail-closed: any import/resolution error (including
    :class:`CommercialEgressNotOptedIn` when a commercial profile is selected
    without the explicit opt-in) yields ``False`` so a commercial reranker is
    never constructed by accident.
    """
    try:
        from ..config.settings import resolve_active_deployment_profile
    except Exception:  # pragma: no cover - settings contract always importable
        return False
    try:
        contract = resolve_active_deployment_profile()
    except Exception:
        return False
    return bool(getattr(contract, "commercial_egress", False))


# Path segment penalties for lexical (BM25/fuzzy) results.
# FTS5 scores are negative; adding a positive penalty degrades rank.
_PATH_PENALTY_RULES: List[Tuple[str, float]] = [
    ("htmlcov/", 10.0),  # coverage HTML — matches every string literally
    ("docs/benchmarks/", 10.0),  # benchmark JSON files contain literal query strings
    ("/tests/", 0.3),  # test files reference queries as test data
    ("makefile", 0.5),  # build files are lower signal than source code
]
_JSON_PENALTY = 0.5  # generic .json data files are lower signal than source code


def _path_score_penalty(file_path: str) -> float:
    """Return an additive BM25 score penalty for non-source paths.

    FTS5 bm25() scores are negative (more negative = better), so adding a
    positive value here degrades a result's rank without altering others.
    """
    p = file_path.replace("\\", "/").lower()
    for segment, penalty in _PATH_PENALTY_RULES:
        if segment in p:
            return penalty
    if p.endswith(".json"):
        return _JSON_PENALTY
    return 0.0


def _filename_token_boost(query: str, file_path: str) -> float:
    """Return a negative BM25 adjustment (rank improvement) when query terms
    appear in the filename stem.

    FTS5 bm25() scores are negative; a negative return value promotes the result.
    Mirrors the _fts_rank_adjustment logic in sqlite_store.py.
    """
    stem = Path(file_path).stem.lower()
    terms = set(re.findall(r"[a-z0-9_]+", query.lower()))
    stem_tokens = set(re.findall(r"[a-z0-9]+", stem))
    overlap = len(terms & stem_tokens)
    return -min(overlap, 3) * 0.6


# Reserve before starting the writer. A stopped provider may still need its
# private loop indefinitely, so neither requests nor cleanup can queue workers.
_SUMMARY_LOOP_SLOTS = threading.BoundedSemaphore(2)


class _SummaryLoopBusy(RuntimeError):
    """Every isolated summary loop is running or draining."""


def _run_coro_blocking(coro: Any) -> Any:
    """Keep ownership through writer completion, then drain stopped providers.

    The caller holds the writer fence. Only the outer coroutine owns persistence.
    It must finish (including rollback) before returning control to the caller.
    Runner shutdown, on the other hand, may wait for a cancelled predictor.
    """
    from contextvars import copy_context

    if not _SUMMARY_LOOP_SLOTS.acquire(blocking=False):
        coro.close()
        raise _SummaryLoopBusy

    finished = threading.Event()
    draining = False
    value: Any = None
    error: BaseException | None = None

    def run_writer() -> None:
        nonlocal value, error, draining
        try:
            with asyncio.Runner() as runner:
                try:
                    value = runner.run(coro)
                except BaseException as exc:
                    error = exc
                # Even with no live tasks, Runner.close() may still have to
                # join the default executor used by a cancelled provider.
                pending = asyncio.all_tasks(runner.get_loop())
                draining = bool(pending) or getattr(value, "blocked_call_reason", None) == "timeout"
                finished.set()
                if pending:
                    # Do not interrupt a provider's cancellation handler with
                    # a second cancel from Runner.close(). Keep its loop alive.
                    for task in pending:
                        if not task.cancelling():
                            task.cancel()
                    runner.run(asyncio.wait(pending))
        except BaseException as exc:
            if finished.is_set():
                logger.warning("Summary loop cleanup failed (%s)", type(exc).__name__)
            else:
                error = exc
        finally:
            _SUMMARY_LOOP_SLOTS.release()
            finished.set()

    try:
        thread = threading.Thread(
            target=copy_context().run, args=(run_writer,), name="summary-closeout", daemon=True
        )
        thread.start()
    except BaseException:
        _SUMMARY_LOOP_SLOTS.release()
        coro.close()
        raise

    # A signal during the wait must not let the caller drop the writer fence.
    interrupted: BaseException | None = None
    while not finished.is_set():
        try:
            finished.wait()
        except BaseException as exc:
            interrupted = exc
    # Let a clean loop release its slot before the next sequential pass.
    # A cancelled provider or executor can still drain under the same cap.
    if not draining:
        thread.join(timeout=0.005)
    if interrupted is not None:
        raise interrupted
    if error is not None:
        raise error
    return value


def _run_blocking_with_timeout(
    func: Any, *, timeout_seconds: float, timeout_message: Optional[str] = None
) -> Any:
    """Report deadline failure only after the worker releases mutation ownership.

    ``timeout_message`` is logged as soon as the deadline passes, because the
    process may exit before this call can raise.
    """
    from mcp_server.core.lifecycle import retirement_watchdog

    result: dict[str, Any] = {}
    error: dict[str, BaseException] = {}

    def _runner() -> None:
        try:
            result["value"] = func()
        except BaseException as exc:  # pragma: no cover - propagated to caller
            error["value"] = exc

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join(timeout_seconds)
    if thread.is_alive():
        # Keep the writer fence until the worker stops, or retire the whole service.
        with retirement_watchdog():
            # Only under the running timer: a full stderr pipe can block this call.
            if timeout_message:
                logger.error(timeout_message)
            thread.join()
        raise TimeoutError(f"Operation exceeded {timeout_seconds:.0f} seconds; worker drained")
    if "value" in error:
        raise error["value"]
    return result.get("value")


# =====================================================================
# Reranker semantic-path capability (RERANKEND / IF-0-RERANKEND-1)
# =====================================================================
#: Text/lexical rerankers degrade a pure-vector semantic ranking, so they are
#: skipped by policy on the semantic path. This is the default capability lookup
#: for reranker *types* the dispatcher builds in-process; individual rerankers
#: may override it by declaring a ``skips_semantic_path`` attribute (see
#: :func:`_reranker_skips_semantic_path`). The endpoint (``rerank.v1``) path is
#: embedding-consistent and does NOT skip.
TEXT_ONLY_RERANKER_TYPES = frozenset({"flashrank", "cross-encoder"})


def _reranker_skips_semantic_path(reranker_type: Optional[str], reranker: Any) -> bool:
    """Whether ``reranker`` must be skipped on the pure-vector semantic path.

    Explicit capability contract (replaces the historical ad-hoc type-tuple
    branch): a reranker may DECLARE its policy via a ``skips_semantic_path``
    attribute; when absent, the decision falls back to the text-only reranker
    type set. This keeps the semantic-skip decision a stated capability rather
    than an inline special case, while requiring no change to the read-only
    reranker classes in ``reranker.py``.
    """
    declared = getattr(reranker, "skips_semantic_path", None)
    if declared is not None:
        return bool(declared)
    return reranker_type in TEXT_ONLY_RERANKER_TYPES


class _SyncDictEndpointReranker:
    """Synchronous ``List[Dict]`` facade over an async canonical :class:`IReranker`.

    The dispatcher's sync search path speaks the ``List[Dict]`` candidate shape
    and the sync ``rerank(query, candidates, top_k) -> List[Dict]`` convention of
    the in-process trio (Voyage/FlashRank/CrossEncoder). This adapter lets that
    exact path drive an async endpoint reranker (e.g.
    :class:`~mcp_server.indexer.reranker.EndpointReranker`) by:

        1. Mapping each candidate dict to a canonical ``SearchResult`` (feeding
           ``_rerank_doc or snippet or file`` into ``snippet`` for parity with
           the trio's document-text preference).
        2. Driving the async reranker through
           :class:`~mcp_server.indexer.reranker.SyncRerankerAdapter` (which uses
           the loop-safe ``run_coroutine_sync`` bridge — never ``asyncio.run``
           inside a running loop).
        3. Reordering the ORIGINAL dict objects by each ``RerankItem``'s
           ``original_rank`` so downstream metadata (``_rerank_doc``,
           ``repository_id``, scores) is preserved.

    Structured outcome signals published by the underlying reranker
    (``last_outcome`` / ``last_diagnostics`` / ``last_fallback``) are mirrored
    onto this adapter after each call so the dispatcher's ``_apply_reranker``
    outcome bookkeeping keeps working unchanged.
    """

    #: Endpoint reranking is embedding-consistent; it is NOT skipped on the
    #: semantic path (unlike in-process text rerankers).
    skips_semantic_path = False

    def __init__(self, async_reranker: Any, *, timeout: Optional[float] = None):
        from ..indexer.reranker import SyncRerankerAdapter

        self._async = async_reranker
        self._sync = SyncRerankerAdapter(async_reranker, timeout=timeout)
        self.last_fallback = None
        self.last_outcome = None
        self.last_diagnostics = None

    def rerank(self, query: str, candidates: List[Dict], top_k: int) -> List[Dict]:
        from ..indexer.reranker import SearchResult as RerankSearchResult

        search_results = [
            RerankSearchResult(
                file_path=c.get("file", ""),
                start_line=c.get("line", 0) or 0,
                end_line=c.get("line_end") or c.get("line") or 0,
                column=0,
                snippet=c.get("_rerank_doc") or c.get("snippet") or c.get("file", ""),
                match_type=c.get("match_type", "endpoint"),
                score=float(c.get("score", 0.0) or 0.0),
                context=c.get("context"),
                generation_key=c.get("_rerank_generation"),
            )
            for c in candidates
        ]

        result = self._sync.rerank(query, search_results, top_k)

        # Mirror any structured signals the async reranker published.
        self.last_fallback = getattr(self._async, "last_fallback", None)
        self.last_outcome = getattr(self._async, "last_outcome", None)
        self.last_diagnostics = getattr(self._async, "last_diagnostics", None)

        if not getattr(result, "is_success", False):
            # Funnel a contract/provider Result failure into the dispatcher's
            # FAILED path. The error string is a contract message (no doc text).
            raise RuntimeError(str(getattr(result, "error", "rerank failed")))

        rerank_result = result.data
        ordered: List[Dict] = []
        for item in rerank_result.results:
            idx = item.original_rank
            if 0 <= idx < len(candidates):
                ordered.append(candidates[idx])
        return ordered[:top_k]


class EnhancedDispatcher:
    """Enhanced dispatcher with dynamic plugin loading and advanced routing capabilities."""

    # Document query patterns - common documentation search terms
    DOCUMENT_QUERY_PATTERNS = [
        r"\b(how\s+to|howto)\b",
        r"\b(getting\s+started|get\s+started)\b",
        r"\b(installation|install|setup)\b",
        r"\b(configuration|configure|config)\b",
        r"\b(api\s+doc|api\s+documentation|api\s+reference)\b",
        r"\b(tutorial|guide|walkthrough)\b",
        r"\b(example|sample|snippet)\b",
        r"\b(readme|documentation|docs)\b",
        r"\b(usage|use\s+case|using)\b",
        r"\b(reference|manual)\b",
        r"\b(faq|frequently\s+asked)\b",
        r"\b(troubleshoot|troubleshooting|debug|debugging|error|errors|issue|issues)\b",
        r"\b(best\s+practice|best\s+practices|convention|conventions)\b",
        r"\b(architecture|design|overview)\b",
        r"\b(changelog|release\s+notes|migration)\b",
    ]

    # Documentation file patterns
    DOCUMENTATION_FILE_PATTERNS = [
        r"readme(\.\w+)?$",
        r"changelog(\.\w+)?$",
        r"contributing(\.\w+)?$",
        r"license(\.\w+)?$",
        r"install(\.\w+)?$",
        r"setup(\.\w+)?$",
        r"guide(\.\w+)?$",
        r"tutorial(\.\w+)?$",
        r"\.md$",
        r"\.rst$",
        r"\.txt$",
        r"docs?/",
        r"documentation/",
    ]

    def __init__(
        self,
        plugins: Optional[List[IPlugin]] = None,
        enable_advanced_features: bool = True,
        use_plugin_factory: bool = True,
        lazy_load: bool = True,
        semantic_search_enabled: Optional[bool] = None,
        memory_aware: bool = True,
        multi_repo_enabled: Optional[bool] = None,
        reranker_type: str = "none",
        plugin_set_registry: Optional[PluginSetRegistry] = None,
        semantic_indexer_registry: Optional[SemanticIndexerRegistry] = None,
        endpoint_rerank_transport: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        registry_path: Optional[Path] = None,
        role_fixture: RoleFixture | None = None,
    ):
        """Initialize the enhanced dispatcher.

        Args:
            plugins: Optional list of pre-instantiated plugins (for backward compatibility)
            enable_advanced_features: Whether to enable advanced routing and aggregation
            use_plugin_factory: Whether to use PluginFactory for dynamic loading
            lazy_load: Whether to lazy-load plugins on demand
            semantic_search_enabled: Whether to enable the dispatcher's generation-scoped
                semantic search. Defaults to enabled except under explicit lexical-only
                deployment. Plugins always have plugin-level semantic search disabled.
            memory_aware: Whether to use memory-aware plugin management
            multi_repo_enabled: Whether to enable multi-repository support (None = auto from env)
            reranker_type: Reranker selection, including the opt-in "role-decision" policy.
            role_fixture: Offline-only predictor and calibration for role tests.
        """
        policy = resolve_inference_policy()
        if policy.lexical_only:
            if semantic_search_enabled or semantic_indexer_registry is not None:
                raise ValueError("lexical_only conflicts with explicit semantic initialization")
            if reranker_type and reranker_type != "none":
                raise ValueError("lexical_only conflicts with an explicit reranker_type")
        if semantic_search_enabled is None:
            # Preserve the Python constructor's legacy default independently of CLI flags.
            semantic_search_enabled = not policy.lexical_only

        self._memory_aware = memory_aware
        self._multi_repo_enabled = multi_repo_enabled

        # Repository-aware plugin components require a per-call ctx; initialized without store.
        self._repo_plugin_loader = None
        self._memory_manager = None

        # Initialize multi-repo manager if enabled
        if multi_repo_enabled is None:
            multi_repo_enabled = os.getenv("MCP_ENABLE_MULTI_REPO", "false").lower() == "true"

        if multi_repo_enabled:
            self._multi_repo_manager = MultiRepositoryManager(central_index_path=registry_path)
            self._cross_repo_coordinator = CrossRepositorySearchCoordinator(
                self._multi_repo_manager
            )
        else:
            self._multi_repo_manager = None
            self._cross_repo_coordinator = None
        self._enable_advanced = enable_advanced_features
        self._use_factory = use_plugin_factory
        self._lazy_load = lazy_load
        self._semantic_enabled = semantic_search_enabled

        # Per-repo plugin registry (P3)
        self._plugin_set_registry: PluginSetRegistry = (
            plugin_set_registry if plugin_set_registry is not None else PluginSetRegistry()
        )
        # Legacy process-global plugin storage for callers that inject a pre-built plugin list.
        self._legacy_plugins: List[IPlugin] = []
        self._lang_cache: Dict[str, IPlugin] = {}
        self._loaded_languages: set[str] = set()
        self._unavailable_languages: set[str] = set()

        # Cache for file hashes to avoid re-indexing unchanged files
        self._file_cache = {}  # path -> (mtime, size, content_hash)
        self._file_cache_lock = threading.RLock()

        # Advanced components
        if self._enable_advanced:
            self._file_matcher = FileTypeMatcher()
            self._router = PluginRouter(self._file_matcher)
            self._aggregator = ResultAggregator()

        # Performance tracking
        self._operation_stats = {
            "searches": 0,
            "lookups": 0,
            "indexings": 0,
            "total_time": 0.0,
            "plugins_loaded": 0,
        }

        # Per-repo semantic indexer registry (P3)
        self._semantic_registry: Optional[SemanticIndexerRegistry] = semantic_indexer_registry
        # Fallback process-global semantic indexer for repos not tracked by the registry.
        self._semantic_indexer_fallback: Optional[SemanticIndexer] = None

        # Initialize reranker
        self._reranker = None  # type: Optional[Any]
        # Retain the configured reranker type so the outcome vocabulary can name
        # the policy identity (e.g. on the semantic-skip path) truthfully.
        self._reranker_type = reranker_type
        self._role_fixture = role_fixture
        # Structured diagnostics for the most recent _apply_reranker call.
        self._last_rerank_diagnostics = None  # type: Optional[Any]
        # Role ranking is constructed per request, never as the shared default.
        if reranker_type and reranker_type not in {"none", "role-decision"}:
            try:
                self._reranker = self._build_reranker(
                    reranker_type, endpoint_rerank_transport=endpoint_rerank_transport
                )
            except Exception as e:
                logger.warning("Failed to initialize reranker: %s", loggable_failure(e))
        # Skip text/lexical rerankers on the pure-vector semantic path. Expressed
        # as an explicit capability contract (see _reranker_skips_semantic_path):
        # a reranker may declare `skips_semantic_path`; otherwise the text-only
        # type set decides. The endpoint (rerank.v1) path is embedding-consistent
        # and does not skip; VoyageReranker ("voyage") is Voyage-consistent too.
        self._reranker_skips_semantic = _reranker_skips_semantic_path(reranker_type, self._reranker)

        # Initialize legacy plugin list (backward compatibility for callers injecting plugins)
        if plugins:
            self._legacy_plugins = plugins
            self._lang_cache = {p.lang: p for p in plugins}
            for plugin in plugins:
                self._loaded_languages.add(getattr(plugin, "lang", "unknown"))
            if self._enable_advanced:
                self._register_plugins_with_router()
        elif use_plugin_factory and not lazy_load:
            self._load_all_plugins()
        # Plugins fixed at construction; admission never depends on plugins that
        # are loaded or released later (#114 review N4).
        self._admission_plugins: Tuple[IPlugin, ...] = tuple(self._legacy_plugins)

        # Compile document query patterns for performance
        self._compiled_doc_patterns = [
            re.compile(pattern, re.IGNORECASE) for pattern in self.DOCUMENT_QUERY_PATTERNS
        ]
        self._compiled_file_patterns = [
            re.compile(pattern, re.IGNORECASE) for pattern in self.DOCUMENTATION_FILE_PATTERNS
        ]

        # Graph analysis components (lazy initialized)
        self._graph_builder: Optional[XRefAdapter] = None
        self._graph_state: Dict[str, _GraphState] = {}

        # Bounded fallback timeout (IF-0-P11-2)
        try:
            _ms = int(os.environ.get("MCP_DISPATCHER_FALLBACK_MS", "2000"))
            if _ms <= 0:
                raise ValueError("non-positive")
            self._fallback_timeout_ms = _ms
        except ValueError, TypeError:
            logger.warning("Invalid MCP_DISPATCHER_FALLBACK_MS value; using default 2000ms")
            self._fallback_timeout_ms = 2000

        # Fallback histogram handle (IF-0-P11-3)
        try:
            from mcp_server.metrics.prometheus_exporter import get_prometheus_exporter

            self._fallback_histogram = get_prometheus_exporter().dispatcher_fallback_histogram
        except Exception as exc:
            record_handled_error(__name__, exc)
            self._fallback_histogram = None

        logger.info("Enhanced dispatcher initialized")

    def _load_all_plugins(self):
        """Load all available plugins using PluginFactory with timeout protection."""
        logger.info("Loading all available plugins with timeout...")

        import signal
        from contextlib import contextmanager

        @contextmanager
        def timeout(seconds):
            def timeout_handler(signum, frame):
                raise TimeoutError(f"Plugin loading timed out after {seconds}s")

            # Only use alarm on Unix-like systems
            if hasattr(signal, "SIGALRM"):
                old_handler = signal.signal(signal.SIGALRM, timeout_handler)
                signal.alarm(seconds)
                try:
                    yield
                finally:
                    signal.alarm(0)
                    signal.signal(signal.SIGALRM, old_handler)
            else:
                # On Windows, just yield without timeout
                yield

        try:
            with timeout(30):  # 30 second timeout for startup plugin loading
                # Use repository-aware loading if available
                if self._repo_plugin_loader and self._memory_aware:
                    languages_to_load = self._repo_plugin_loader.get_required_plugins()
                    priority_order = self._repo_plugin_loader.get_priority_languages()
                    self._repo_plugin_loader.log_loading_plan()

                    for lang in priority_order:
                        if lang in languages_to_load:
                            try:
                                if self._memory_manager:
                                    plugin = self._memory_manager.get_plugin(lang)
                                else:
                                    plugin = PluginFactory.create_plugin(
                                        lang, None, _PLUGIN_LEVEL_SEMANTIC
                                    )

                                if plugin:
                                    self._legacy_plugins.append(plugin)
                                    self._lang_cache[lang] = plugin
                                    self._loaded_languages.add(lang)
                                    self._operation_stats["plugins_loaded"] += 1
                                    self._repo_plugin_loader.mark_loaded(lang)
                            except PluginUnavailableError as e:
                                logger.info(
                                    "Skipping unavailable plugin for %s: %s",
                                    lang,
                                    e.state,
                                )
                                self._unavailable_languages.add(lang)
                            except Exception as e:
                                logger.error(f"Failed to load {lang} plugin: {type(e).__name__}")
                else:
                    all_plugins = PluginFactory.create_all_plugins(
                        sqlite_store=None,
                        enable_semantic=_PLUGIN_LEVEL_SEMANTIC,
                    )

                    for lang, plugin in all_plugins.items():
                        self._legacy_plugins.append(plugin)
                        self._lang_cache[lang] = plugin
                        self._loaded_languages.add(lang)
                        self._operation_stats["plugins_loaded"] += 1

                if self._enable_advanced:
                    self._register_plugins_with_router()

                logger.info(
                    f"Loaded {len(self._legacy_plugins)} plugins: {', '.join(sorted(self._loaded_languages))}"
                )

        except TimeoutError as e:
            logger.warning(f"Plugin loading timeout: {type(e).__name__}")
            self._legacy_plugins = []
            self._loaded_languages = set()
        except Exception as e:
            logger.error(f"Plugin loading failed: {type(e).__name__}")
            self._legacy_plugins = []
            self._loaded_languages = set()

    def _cached_plugin_for_language(self, language: str) -> Optional[IPlugin]:
        """Resolve factory keys and directly injected worker names."""
        owner = self._lang_cache.get(language)
        if owner is None and language in _LEGACY_PLUGIN_NAMES:
            owner = self._lang_cache.get(_LEGACY_PLUGIN_NAMES[language])
        return owner

    def _ensure_plugin_loaded(self, language: str) -> Optional[IPlugin]:
        """Ensure a plugin for the given language is loaded.

        Args:
            language: Language code (e.g., 'python', 'go')

        Returns:
            Plugin instance or None if not available
        """
        # Normalize language
        language = language.lower().replace("-", "_")

        # Check if already loaded
        if (owner := self._cached_plugin_for_language(language)) is not None:
            return owner

        # The sweep thread and indexing threads can both reach this; serialize
        # the load so plugin collections are never mutated concurrently.
        with self._plugin_load_guard():
            return self._ensure_plugin_loaded_locked(language)

    def _plugin_load_guard(self) -> threading.RLock:
        lock = self.__dict__.get("_plugin_load_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_plugin_load_lock", threading.RLock())
        return lock

    def _ensure_plugin_loaded_locked(self, language: str) -> Optional[IPlugin]:
        if (owner := self._cached_plugin_for_language(language)) is not None:
            return owner

        # If not using factory or already tried to load, return None
        if (
            not self._use_factory
            or language in self._loaded_languages
            or language in self._unavailable_languages
        ):
            return None

        # Try to load the plugin
        try:
            logger.info(f"Lazy loading plugin for {language}")
            plugin = PluginFactory.create_plugin(
                language,
                sqlite_store=None,
                enable_semantic=_PLUGIN_LEVEL_SEMANTIC,
            )

            # Add to legacy collections
            self._legacy_plugins.append(plugin)
            self._lang_cache[language] = plugin
            self._loaded_languages.add(language)
            self._operation_stats["plugins_loaded"] += 1

            # Register with router if needed
            if self._enable_advanced:
                capabilities = self._detect_plugin_capabilities(plugin)
                self._router.register_plugin(plugin, capabilities)

            logger.info(f"Successfully loaded {language} plugin")
            return plugin

        except PluginUnavailableError as e:
            logger.info("No plugin available for %s: %s", language, e.state)
            self._unavailable_languages.add(language)
            return None
        except Exception as e:
            logger.error(f"Unexpected plugin load failure for {language}: {type(e).__name__}")
            self._loaded_languages.add(language)  # Mark as attempted
            return None

    def _ensure_plugin_for_file(self, path: Path) -> Optional[IPlugin]:
        """Ensure a plugin is loaded for the given file.

        Args:
            path: File path

        Returns:
            Plugin instance or None if not available
        """
        # Get language from file extension
        extension = path.suffix.lower()
        language = get_language_by_extension(extension)

        if language:
            return self._ensure_plugin_loaded(language)

        # Fallback: try all loaded legacy plugins
        for plugin in self._legacy_plugins:
            if plugin.supports(path):
                return plugin

        return None

    def _register_plugins_with_router(self):
        """Register legacy plugins with the router and assign capabilities."""
        for plugin in self._legacy_plugins:
            capabilities = self._detect_plugin_capabilities(plugin)
            self._router.register_plugin(plugin, capabilities)

    def _detect_plugin_capabilities(self, plugin: IPlugin) -> List[PluginCapability]:
        """Detect capabilities for a plugin based on its language and features."""
        capabilities = []
        lang = getattr(plugin, "lang", "unknown")

        # Base capabilities all plugins have
        capabilities.append(
            PluginCapability(
                "syntax_analysis",
                "1.0",
                f"{lang} syntax analysis",
                priority=70,
                metadata={"language": lang},
            )
        )

        capabilities.append(
            PluginCapability(
                "code_search",
                "1.0",
                f"{lang} code search",
                priority=80,
                metadata={"language": lang},
            )
        )

        # Check for semantic search capability
        if hasattr(plugin, "_enable_semantic") and plugin._enable_semantic:
            capabilities.append(
                PluginCapability(
                    "semantic_search",
                    "1.0",
                    f"{lang} semantic search",
                    priority=90,
                    metadata={"language": lang},
                )
            )

        # Language-specific capabilities
        if lang == "python":
            capabilities.extend(
                [
                    PluginCapability("refactoring", "1.0", "Python refactoring support", 75),
                    PluginCapability("type_analysis", "1.0", "Python type analysis", 85),
                ]
            )
        elif lang in ["javascript", "typescript"]:
            capabilities.extend(
                [
                    PluginCapability("linting", "1.0", "JavaScript/TypeScript linting", 85),
                    PluginCapability("bundling_analysis", "1.0", "Module bundling analysis", 70),
                    PluginCapability("framework_support", "1.0", "Framework-specific support", 75),
                ]
            )
        elif lang in ["c", "cpp"]:
            capabilities.extend(
                [
                    PluginCapability("compilation_analysis", "1.0", "Compilation analysis", 80),
                    PluginCapability("memory_analysis", "1.0", "Memory usage analysis", 70),
                    PluginCapability("performance_profiling", "1.0", "Performance profiling", 75),
                ]
            )
        elif lang in ["go", "rust"]:
            capabilities.extend(
                [
                    PluginCapability("package_analysis", "1.0", f"{lang} package analysis", 80),
                    PluginCapability(
                        "concurrency_analysis",
                        "1.0",
                        f"{lang} concurrency analysis",
                        75,
                    ),
                ]
            )
        elif lang in ["java", "kotlin", "scala"]:
            capabilities.extend(
                [
                    PluginCapability("jvm_analysis", "1.0", "JVM bytecode analysis", 75),
                    PluginCapability("build_tool_integration", "1.0", "Build tool integration", 70),
                ]
            )

        return capabilities

    def plugins(self) -> List[IPlugin]:
        """Return all loaded legacy plugins."""
        return list(self._legacy_plugins)

    def _managed_plugin_count(self, repo_id: str) -> int:
        """Read managed worker count without requiring newer test doubles."""
        loaded_count = getattr(self._plugin_set_registry, "loaded_count", None)
        if callable(loaded_count):
            try:
                count = loaded_count(repo_id)
                if isinstance(count, int):
                    return count
            except Exception as exc:
                logger.warning("Per-repo plugin count failed: %s", type(exc).__name__)
        snapshot_fn = getattr(self._plugin_set_registry, "resource_snapshot", None)
        if callable(snapshot_fn):
            try:
                reserved = getattr(snapshot_fn(), "reserved_workers", None)
                if isinstance(reserved, int):
                    return reserved
            except Exception as exc:
                logger.warning("Plugin resource snapshot failed: %s", type(exc).__name__)
        return len(self._plugin_set_registry.plugins_for(repo_id))

    def shutdown(self) -> None:
        """Close managed plugin workers and any explicitly injected adapters."""
        failures = []
        owners = [
            ("semantic", self._semantic_registry, "shutdown"),
            ("plugins", self._plugin_set_registry, "shutdown"),
            ("repositories", self._multi_repo_manager, "close"),
            *(("legacy plugin", plugin, "close") for plugin in self._legacy_plugins),
        ]
        for name, owner, method in owners:
            stop = getattr(owner, method, None)
            if callable(stop):
                try:
                    stop()
                except Exception as exc:
                    failures.append(f"{name} ({type(exc).__name__})")
                    logger.warning("%s shutdown failed: %s", name, type(exc).__name__)
        if failures:
            raise RuntimeError("Dispatcher cleanup failed: " + ", ".join(failures))
        self._legacy_plugins.clear()
        self._lang_cache.clear()

    def supported_languages(self) -> List[str]:
        """Get list of all supported languages (loaded and available)."""
        if self._use_factory:
            return PluginFactory.get_supported_languages()
        else:
            return list(self._lang_cache.keys())

    def _get_file_hash(self, content: str) -> str:
        """Compute SHA-256 hash of file content."""
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    @staticmethod
    def _hash_file_bytes(path: Path) -> str:
        """Compute SHA-256 hash of raw file bytes (used for TOCTOU guard)."""
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _remember_indexed_path(self, ctx: RepoContext, path: Path, content: str) -> None:
        """Only reusable worktree paths belong in the dispatcher cache."""
        if ctx.staging:
            return
        try:
            stat = path.stat()
        except OSError:
            return
        digest = self._get_file_hash(content)
        with self._file_cache_lock:
            self._file_cache[str(path)] = (stat.st_mtime, stat.st_size, digest)

    def _should_reindex(
        self, path: Path, content: str, store: Optional[SQLiteStore] = None
    ) -> bool:
        """Return True if the file needs to be (re-)indexed."""
        if isinstance(store, SQLiteStore):
            persisted = store.get_file(path)
            if not persisted or persisted.get("content_hash") != self._get_file_hash(content):
                return True
        key = str(path)
        with self._file_cache_lock:
            if key not in self._file_cache:
                return True
            cached_mtime, cached_size, cached_hash = self._file_cache[key]
        try:
            stat = path.stat()
            if stat.st_mtime == cached_mtime and stat.st_size == cached_size:
                return False
            return self._get_file_hash(content) != cached_hash
        except OSError:
            return True

    def _match_plugin(self, ctx: Union[RepoContext, Path], path: Optional[Path] = None) -> IPlugin:
        """Match a plugin for the given file path."""
        repo_ctx: Optional[RepoContext]
        if path is None:
            repo_ctx = None
            target_path = Path(ctx)  # type: ignore[arg-type]
        else:
            repo_ctx = ctx  # type: ignore[assignment]
            target_path = path

        language = get_language_by_extension(target_path.suffix.lower())
        if language is None:
            # Keep registration order for explicit custom extensions.
            for plugin in self._legacy_plugins:
                if plugin.supports(target_path):
                    return plugin
        else:
            matches = self._registered_file_candidates(repo_ctx, target_path, language)
            if matches:
                return matches[0][0]
        raise RuntimeError(f"{NO_PLUGIN_ERROR_PREFIX}{target_path}")

    def get_plugins_for_file(self, ctx: RepoContext, path: Path) -> List[Tuple[IPlugin, float]]:
        """Get plugins eligible to index the file, with confidence scores."""
        language = get_language_by_extension(path.suffix.lower())
        if language is not None:
            return self._registered_file_candidates(ctx, path, language)
        if self._legacy_plugins and self._enable_advanced and self._router:
            return [(r.plugin, r.confidence) for r in self._router.route_file(path)]
        return [(p, 1.0) for p in self._legacy_plugins if p.supports(path)]

    def _registered_file_candidates(
        self, ctx: Optional[RepoContext], path: Path, language: str
    ) -> List[Tuple[IPlugin, float]]:
        """Keep injected, eager and lazy workers on the same extension owner."""
        if self._legacy_plugins:
            owner = self._cached_plugin_for_language(language)
            if owner is not None:
                return [(owner, 1.0)] if owner.supports(path) else []

            # Preserve explicit custom handlers and the disabled-language
            # compatibility path. Never substitute a different built-in worker
            # for an enabled owner (e.g. JS for a TSX file).
            enabled = PluginFactory.get_plugin_availability(language)["state"] == "enabled"
            for plugin in self._legacy_plugins:
                if enabled and (
                    plugin.lang in LANGUAGE_CONFIGS or plugin.lang in _LEGACY_PLUGIN_NAMES.values()
                ):
                    continue
                if plugin.supports(path):
                    return [(plugin, 1.0)]

        if ctx is not None:
            managed = self._plugin_set_registry.plugins_for_file(ctx, path)
            if managed:
                return managed
            if PluginFactory.get_plugin_availability(language)["state"] != "enabled":
                compatibility_plugin = self._ensure_plugin_loaded(language)
                if compatibility_plugin:
                    return [(compatibility_plugin, 1.0)]
        return []

    def _is_document_symbol(self, row: Dict) -> bool:
        language = row.get("language")
        return (
            language in {"markdown", "plaintext", "rst", "latex"}
            or row["kind"] in {"document", "heading", "section", "chunk"}
            or bool(json.loads(row.get("metadata") or "{}").get("in_code_block"))
            or (
                language not in LANGUAGE_CONFIGS
                and self._is_documentation_file(row.get("file_path") or "")
            )
        )

    def _symbol_definition_rank(
        self, row: Dict, symbol: str, *, prefer_non_init: bool = False
    ) -> tuple:
        """Rank source definitions before documents, then exact names and stable locations."""
        path = row.get("relative_path") or row.get("file_path") or ""
        return (
            self._is_document_symbol(row),
            # C++: ``class Foo;`` and the like come after the definition (#231).
            f'"{SECONDARY_KEY}": true' in (row.get("metadata") or ""),
            row["name"] != symbol,
            # A constructor has the name of its type; a local function is seen nowhere else.
            row["kind"] in {"constructor", "local_function"},
            prefer_non_init and path.replace("\\", "/").rsplit("/", 1)[-1] == "__init__.py",
            path,
            row["line_start"],
            row.get("line_end") or row["line_start"],
            row["kind"],
            row.get("qualified_name") or row["name"],
        )

    def _ranked_definitions(
        self, rows: Iterable[Dict], symbol: str, *, prefer_non_init: bool = False
    ) -> List[Dict]:
        rows = sorted(
            rows,
            key=lambda row: self._symbol_definition_rank(
                row, symbol, prefer_non_init=prefer_non_init
            ),
        )

        def one_line_of_c(row: Dict) -> bool:
            return row.get("language") == "c" and row["line_start"] == row.get("line_end")

        if rows and rows[0]["kind"] in ("enum", "struct") and one_line_of_c(rows[0]):
            # Often only a mention, such as ``struct foo *next;``: C rows do not tell (#231).
            for place, row in enumerate(rows):
                if (
                    row["name"] == rows[0]["name"]
                    and row["kind"] in ("class", "enum", "struct", "union")
                    and not one_line_of_c(row)
                    and not any(self._symbol_definition_rank(row, symbol)[:2])
                ):
                    rows.insert(0, rows.pop(place))
                    break
        return rows

    @staticmethod
    def _display_symbol(row: Dict, count: int) -> str:
        """Disambiguate repeated leaves while preserving unique bare names."""
        if count > 1 and row.get("qualified_name"):
            return row["qualified_name"]
        return row["name"]

    @staticmethod
    def _fallback_extension(ctx: RepoContext, symbol: str) -> Optional[str]:
        """A legacy BM25 hit can guide plugin selection, never define the symbol."""
        store = ctx.sqlite_store
        if not store:
            return None
        literal = '"' + symbol.replace('"', '""') + '"'
        hints = shown_hits(
            lambda n: store.search_bm25(literal, table="bm25_content", limit=n),
            1,
            ctx.workspace_root,
        )
        path = hints[0].get("filepath") if hints else None
        return os.path.splitext(path)[1].lower() if isinstance(path, str) else None

    def lookup(self, ctx: RepoContext, symbol: str, limit: int = 20) -> Optional[SymbolDef]:
        """Look up symbol definition within ctx.repo_id."""
        _hp_t0 = time.perf_counter()
        start_time = time.time()

        try:
            # Definitions come from parsed symbol records; BM25 only supplies a fallback hint.
            if ctx.sqlite_store:
                try:
                    rows = [
                        row
                        for row in ctx.sqlite_store.get_symbol(symbol, include_aliases=True)
                        if may_show(row["file_path"], ctx.workspace_root)
                    ]
                    if rows:
                        row = self._ranked_definitions(rows, symbol)[0]
                        name, kind = self._display_symbol(row, len(rows)), row["kind"]
                        line, end_line = row["line_start"], row["line_end"]
                        return {
                            "symbol": name,
                            "kind": kind,
                            "language": row["language"] or "unknown",
                            "signature": row["signature"] or f"{kind} {name}",
                            "doc": row["documentation"],
                            "defined_in": row["file_path"],
                            **({"match_count": len(rows)} if len(rows) > 1 else {}),
                            "line": line or 1,
                            "start_line": line or 1,
                            "end_line": end_line or line or 1,
                            "span": (0, len(name)),
                        }

                except sqlite3.OperationalError as exc:
                    if not legacy_symbol_table_missing(ctx.sqlite_store, exc):
                        raise

            repo_plugins = self._plugin_set_registry.plugins_for(ctx.repo_id)

            result = run_gated_fallback(
                plugins=repo_plugins,
                symbol=symbol,
                source_ext=self._fallback_extension(ctx, symbol),
                timeout_ms=self._fallback_timeout_ms,
                histogram=self._fallback_histogram,
                accept=lambda found: may_show(found.get("defined_in"), ctx.workspace_root),
            )

            self._operation_stats["lookups"] += 1
            self._operation_stats["total_time"] += time.time() - start_time
            if result and not matches_symbol_name(result["symbol"], result["kind"], symbol):
                return None
            return result

        except Exception as e:
            logger.error("Symbol lookup failed (%s)", type(e).__name__)
            raise
        finally:
            try:
                from mcp_server.metrics.prometheus_exporter import get_prometheus_exporter

                _hist = get_prometheus_exporter().dispatcher_lookup_histogram
                if _hist is not None:
                    _hist.observe(time.perf_counter() - _hp_t0)
            except Exception as exc:
                record_handled_error(__name__, exc)
                pass

    def _is_document_query(self, query: str) -> bool:
        """Check if the query is looking for documentation.

        Args:
            query: Search query string

        Returns:
            True if this appears to be a documentation query
        """
        query_lower = query.lower()

        # Check against document query patterns
        for pattern in self._compiled_doc_patterns:
            if pattern.search(query_lower):
                return True

        # Check for question words at the beginning
        question_starters = [
            "how",
            "what",
            "where",
            "when",
            "why",
            "can",
            "is",
            "does",
            "should",
        ]
        first_word = query_lower.split()[0] if query_lower.split() else ""
        if first_word in question_starters:
            return True

        return False

    def _expand_document_query(self, query: str) -> List[str]:
        """Expand a document query with related terms for better search coverage.

        Args:
            query: Original search query

        Returns:
            List of expanded query variations
        """
        expanded_queries = [query]  # Always include original
        query_lower = query.lower()

        # Common expansions for documentation queries
        expansions = {
            "install": ["installation", "setup", "getting started", "requirements"],
            "config": [
                "configuration",
                "configure",
                "settings",
                "options",
                "parameters",
            ],
            "api": ["api documentation", "api reference", "endpoint", "method"],
            "how to": ["tutorial", "guide", "example", "usage"],
            "example": ["sample", "snippet", "demo", "code example"],
            "error": ["troubleshoot", "debug", "issue", "problem", "fix"],
            "getting started": ["quickstart", "tutorial", "introduction", "setup"],
            "guide": ["tutorial", "documentation", "walkthrough", "how to"],
            "usage": ["how to use", "example", "api", "reference"],
        }

        # Apply expansions
        for term, related_terms in expansions.items():
            if term in query_lower:
                for related in related_terms:
                    # Replace the term with related term
                    expanded = query_lower.replace(term, related)
                    if expanded != query_lower and expanded not in expanded_queries:
                        expanded_queries.append(expanded)

                # Also add queries with additional terms
                for related in related_terms[:2]:  # Limit to avoid too many queries
                    expanded = f"{query} {related}"
                    if expanded not in expanded_queries:
                        expanded_queries.append(expanded)

        # Add file-specific searches for common documentation files
        if self._is_document_query(query):
            # Extract the main topic from the query
            topic_words = []
            for word in query.lower().split():
                if word not in [
                    "how",
                    "to",
                    "the",
                    "a",
                    "an",
                    "is",
                    "are",
                    "what",
                    "where",
                    "when",
                ]:
                    topic_words.append(word)

            if topic_words:
                topic = " ".join(topic_words[:2])  # Use first two topic words
                expanded_queries.extend(
                    [
                        f"README {topic}",
                        f"{topic} documentation",
                        f"{topic} docs",
                        f"{topic} guide",
                    ]
                )

        # Remove duplicates while preserving order
        seen = set()
        unique_queries = []
        for q in expanded_queries:
            if q not in seen:
                seen.add(q)
                unique_queries.append(q)

        return unique_queries[:10]  # Limit to 10 queries max

    def _is_documentation_file(self, file_path: str) -> bool:
        """Check if a file path is likely a documentation file.

        Args:
            file_path: Path to check

        Returns:
            True if this appears to be a documentation file
        """
        path_lower = file_path.lower()

        for pattern in self._compiled_file_patterns:
            if pattern.search(path_lower):
                return True

        return False

    def _adjust_ranking_for_documents(
        self, query: str, results: List[AggregatedResult]
    ) -> List[AggregatedResult]:
        """Adjust ranking to prioritize documentation files for document queries.

        Args:
            query: Original search query
            results: List of aggregated results

        Returns:
            Re-ranked results with documentation prioritized
        """
        if not self._is_document_query(query):
            return results

        # Separate documentation and code results
        doc_results = []
        code_results = []

        for result in results:
            if self._is_documentation_file(result.primary_result.get("file", "")):
                # Boost documentation files for document queries
                result.rank_score *= 1.5
                result.metadata["doc_boost"] = True
                doc_results.append(result)
            else:
                code_results.append(result)

        # Sort each group by rank score
        doc_results.sort(key=lambda r: r.rank_score, reverse=True)
        code_results.sort(key=lambda r: r.rank_score, reverse=True)

        # Combine with documentation files first
        return doc_results + code_results

    def _candidate_limit(self, limit: int, *, semantic: bool) -> int:
        """Oversample only for active rerankers, with at most 50 extra rows."""
        if self._reranker is None or (semantic and self._reranker_skips_semantic):
            return limit
        return limit + min(limit * 2, 50)

    def _rank_matches(
        self,
        store: Optional[SQLiteStore],
        query: str,
        candidates: List[Dict],
        limit: int,
        *,
        semantic: bool = False,
    ) -> List[Dict]:
        """Apply the display limit after reranking and strip private evidence."""
        if not candidates:
            return []
        ranked = self._apply_reranker(store, query, candidates, limit, semantic_source=semantic)
        return [
            {key: value for key, value in row.items() if not key.startswith("_rerank_")}
            for row in ranked[:limit]
        ]

    @staticmethod
    def _semantic_candidate(result: Dict, source: Optional[Dict] = None) -> Dict:
        """Map a selected writer point or legacy hit without copying private payload fields."""
        source = source or {}
        file_path = (
            result.get("relative_path")
            or result.get("file")
            or result.get("path")
            or result.get("file_path")
            or result.get("filepath")
            or source.get("file", "")
        )
        span = result.get("span")
        if not isinstance(span, (list, tuple)):
            span = ()
        line = (
            span[0]
            if span
            else result.get("line") or result.get("start_line") or source.get("line", 1)
        )
        end = (
            span[1]
            if len(span) > 1
            else result.get("line_end") or result.get("end_line") or source.get("line_end")
        )
        # A file summary intentionally has no source body. Never substitute
        # embedding text or a different chunk just because a file is known.
        body = result.get("content") or result.get("code") or result.get("snippet") or ""
        if not body and result.get("kind") != "file_summary":
            body = source.get("snippet") or ""
        excerpt = result.get("content") or result.get("snippet") or body
        snippet = "\n".join(excerpt[:1000].split("\n")[:5])
        score = result.get("score", 0.0)
        if not source and "/artifacts/" in file_path.replace("\\", "/").lower():
            score *= 0.85
        candidate = {
            "file": file_path,
            "line": line,
            "line_end": end,
            "symbol": result.get("symbol"),
            "snippet": snippet,
            "score": score,
            "language": result.get("language")
            or (result.get("metadata") or {}).get("language")
            or "unknown",
            "semantic_source": result.get("semantic_source") or "semantic",
            "semantic_profile_id": result.get("semantic_profile_id"),
            "semantic_collection_name": result.get("semantic_collection_name"),
            "_rerank_doc": body,
        }
        if source.get("source_metadata") is not None:
            candidate["source_metadata"] = source["source_metadata"]
        return candidate

    def _semantic_matches(
        self,
        ctx: RepoContext,
        indexer: SemanticIndexer,
        query: str,
        limit: int,
        filters: Dict[str, Any],
        include_source_metadata: bool,
    ) -> List[Dict]:
        store = ctx.sqlite_store
        pool = self._candidate_limit(limit, semantic=True)
        chunks = {}
        if filters:
            if store is None:
                raise SemanticSearchFailure("Source metadata store is unavailable")
            # Restrict vectors before top-k, using source ids for all split points.
            rows = [
                row
                for row in store.search_chunks_by_source_metadata(
                    **filters, query=None, limit=None, include_chunk_id=True
                )
                if may_show(row["file"], ctx.workspace_root)
            ]
            chunks = {row["chunk_id"]: row for row in rows}
            if len(chunks) != len(rows):
                raise SemanticSearchFailure("Ambiguous source chunk identity")
            if not chunks:
                return []
            points = indexer.search(query=query, limit=pool, source_chunk_ids=list(chunks))
        else:
            points = shown_points(
                lambda **scope: indexer.search(query=query, limit=pool, **scope),
                store,
                ctx.workspace_root,
                lambda point: self._semantic_candidate(point)["file"],
            )

        candidates = []
        for point in points:
            identity = point.get("source_chunk_id") or point.get("chunk_id")
            source = chunks.get(identity)
            if filters and source is None:
                raise SemanticSearchFailure("Vector result escaped source filter")
            candidate = self._semantic_candidate(point, source)
            if source:
                # Chunk ids can be file-local in imported history. Never
                # combine one file's body with another file's metadata.
                root = Path(ctx.workspace_root)
                if root / candidate["file"] != root / source["file"]:
                    raise SemanticSearchFailure("Vector file escaped source filter")
                candidate["file"] = source["file"]
            if include_source_metadata and not filters and store and identity:
                file = store.get_file_by_path(candidate["file"])
                if file is not None:
                    chunk = store.get_chunk_by_chunk_id(identity, file_id=file["id"])
                    if chunk and chunk.get("metadata"):
                        metadata = chunk["metadata"]
                        if isinstance(metadata, str):
                            metadata = json.loads(metadata)
                        matched = extract_matching_source_metadata(metadata)
                        if matched:
                            candidate["source_metadata"] = matched
            candidates.append(candidate)
        candidates.sort(key=lambda item: item["score"], reverse=True)
        return self._rank_matches(store, query, candidates, limit, semantic=True)

    def _lexical_matches(
        self,
        store: SQLiteStore,
        query: str,
        limit: int,
        filters: Dict[str, Any],
        include_source_metadata: bool = False,
        *,
        ctx: RepoContext,
        ranking: RoleRanking | None = None,
        role_request: RoleRequest | None = None,
    ) -> List[Dict]:
        words = lexical_terms(query)
        pool = limit if ranking is not None else self._candidate_limit(limit, semantic=False)
        if filters:
            # This search reads every record anyway, so it ranks only those that may be shown.
            rows = store.search_chunks_by_source_metadata(
                **filters,
                query=query,
                limit=pool,
                include_chunk_id=False,
                shown=(
                    (lambda path: may_show(path, ctx.workspace_root))
                    if configured_roots()
                    else None
                ),
            )
            candidates = [{**row, "_rerank_doc": row.get("snippet", "")} for row in rows]
            return self._rank_matches(store, query, candidates, limit)

        intent, sym_name, kind_hint = classify_query_intent(query)
        if intent == QueryIntent.SYMBOL:
            symbols = self._symbol_route(
                store,
                sym_name,
                kind_hint,
                limit,
                include_source_metadata=include_source_metadata,
                workspace_root=ctx.workspace_root,
            )
            if symbols:
                if ranking is None or role_request is None:
                    return symbols
                candidates = symbols
                if len(symbols) < limit:
                    candidates, stopped = self._expand_role_symbols(
                        ctx, store, sym_name, limit, symbols, ranking, include_source_metadata
                    )
                    if stopped:
                        role_request.skip(stopped)
                        if role_request.diagnostics is not None:
                            role_request.diagnostics["returned_count"] = len(symbols)
                        return symbols
                return self._rank_role_hits(ctx, query, candidates, symbols, ranking, role_request)

        candidates = [
            lexical_candidate(
                store,
                row,
                words,
                include_source_metadata=include_source_metadata,
            )
            for row in self._scored_lexical_rows(ctx, store, query, limit)[:pool]
        ]
        if candidates and ranking is not None and role_request is not None:
            ranked = self._rank_role_hits(ctx, query, candidates, candidates, ranking, role_request)
            return [
                {key: value for key, value in row.items() if not key.startswith("_rerank_")}
                for row in ranked
            ]
        return self._rank_matches(store, query, candidates, limit)

    @staticmethod
    def _scored_lexical_rows(
        ctx: RepoContext, store: SQLiteStore, query: str, limit: int
    ) -> List[Dict]:
        # Oversample before path penalties, then hydrate only the ranking pool.
        # FTS5 scores are negative: smaller values are better.
        scored = []
        for row in shown_hits(
            lambda n: lexical_rows(store, query, n, expand=True),
            max(limit * 8, 50),
            ctx.workspace_root,
            lexical_path,
            cut=False,
        ):
            path = row.get("filepath") or row.get("file_path", "")
            score = (
                row.get("score", 0.0)
                + _path_score_penalty(path)
                + _filename_token_boost(query, path)
            )
            scored.append({**row, "score": score})
        scored.sort(key=lambda row: row["score"])
        return scored

    def _symbol_route(
        self,
        sqlite_store: Optional[SQLiteStore],
        name: str,
        kind: Optional[str],
        limit: int,
        *,
        include_source_metadata: bool = False,
        workspace_root: Optional[Path] = None,
    ) -> List[Dict]:
        """Query the symbols table directly and return search-result-shaped dicts."""
        if not sqlite_store:
            return []

        def definitions(kind: Optional[str] = None) -> List[Dict]:
            rows = sqlite_store.get_symbol(name, kind=kind, include_aliases=True)
            return [row for row in rows if may_show(row.get("file_path"), workspace_root)]

        try:
            rows = definitions(kind)
            if kind and all(self._is_document_symbol(row) for row in rows):
                # A document matching the kind hint must not hide a source method.
                rows = definitions()
            # Keep the existing re-export penalty for unqualified search only.
            bare = "." not in name and "::" not in name
            rows = self._ranked_definitions(rows, name, prefer_non_init=bare)
            results = []
            for row in rows[:limit]:
                file_path = row.get("file_path", "")
                snippet = row.get("signature") or row.get("documentation") or ""
                metadata = None
                if include_source_metadata:
                    try:
                        metadata = extract_matching_source_metadata(
                            sqlite_store.find_symbol_chunk_metadata(row["file_id"], row["id"])
                        )
                    except Exception as exc:
                        record_handled_error(__name__, exc)
                results.append(
                    {
                        "file": file_path,
                        "line": row.get("line_start", 1),
                        "line_end": row.get("line_end"),
                        "symbol": self._display_symbol(row, len(rows)),
                        **({"source_metadata": metadata} if metadata is not None else {}),
                        **({"match_count": len(rows)} if len(rows) > 1 else {}),
                        "snippet": snippet,
                        "score": 1.0,
                        "language": row.get("language") or "unknown",
                    }
                )
            return results
        except sqlite3.OperationalError as exc:
            if legacy_symbol_table_missing(sqlite_store, exc):
                return []
            raise

    @classmethod
    def wrap_endpoint_reranker(
        cls, async_reranker: Any, *, timeout: Optional[float] = None
    ) -> "_SyncDictEndpointReranker":
        """Wrap an async canonical :class:`IReranker` for the sync dispatcher path.

        Returns a :class:`_SyncDictEndpointReranker` that presents the sync
        ``rerank(query, List[Dict], top_k) -> List[Dict]`` convention while
        driving ``async_reranker`` through the loop-safe sync/async bridge. This
        is the single seam used both by ``_build_reranker`` (production wiring)
        and by tests.
        """
        return _SyncDictEndpointReranker(async_reranker, timeout=timeout)

    def _build_reranker(
        self,
        reranker_type: str,
        *,
        endpoint_rerank_transport: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> Optional[Any]:
        """Construct the reranker object for ``reranker_type`` or ``None``.

        In-process trio (Voyage/FlashRank/CrossEncoder) present the sync
        ``List[Dict]`` interface directly. The canonical ``endpoint`` type routes
        through :class:`_SyncDictEndpointReranker` over an injected ``rerank.v1``
        transport; with no transport it fails safe to ``None`` rather than
        constructing a broken reranker.
        """
        from ..indexer.reranker import (
            CrossEncoderReranker,
            EndpointReranker,
            FlashRankReranker,
            VoyageReranker,
        )

        if reranker_type in _COMMERCIAL_RERANKER_TYPES and not _active_profile_permits_commercial():
            logger.warning(
                "Commercial reranker '%s' requested but the active deployment "
                "profile does not permit commercial egress; disabling reranker",
                reranker_type,
            )
            return None

        if reranker_type == "voyage":
            voyage_model = os.getenv("VOYAGE_RERANK_MODEL", "rerank-2")
            logger.info(f"Reranker initialized: VoyageReranker model={voyage_model}")
            return VoyageReranker(model=voyage_model)
        if reranker_type == "flashrank":
            flashrank_model = os.getenv("FLASHRANK_MODEL", "ms-marco-MiniLM-L-12-v2")
            logger.info(f"Reranker initialized: FlashRankReranker model={flashrank_model}")
            return FlashRankReranker(model=flashrank_model)
        if reranker_type == "cross-encoder":
            ce_model = os.getenv("CROSS_ENCODER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")
            logger.info(f"Reranker initialized: CrossEncoderReranker model={ce_model}")
            return CrossEncoderReranker(model=ce_model)
        if reranker_type == "endpoint":
            if endpoint_rerank_transport is None:
                logger.warning(
                    "reranker_type 'endpoint' requires an injected rerank.v1 "
                    "transport; disabling reranker"
                )
                return None
            provider = os.getenv("RERANK_ENDPOINT_PROVIDER", "endpoint")
            endpoint = EndpointReranker(endpoint_rerank_transport, provider=provider)
            logger.info(f"Reranker initialized: EndpointReranker provider={provider}")
            return self.wrap_endpoint_reranker(
                endpoint, timeout=_get_endpoint_rerank_timeout_seconds()
            )
        logger.warning(f"Unknown reranker_type '{reranker_type}', disabling reranker")
        return None

    def _record_rerank_diagnostics(self, diagnostics) -> None:
        """Store and log a structured rerank outcome.

        Only ids, counts, provider names, timings, and errors are recorded —
        never raw code, snippet, or document text.
        """
        self._last_rerank_diagnostics = diagnostics
        logger.info("rerank outcome: %s", diagnostics.to_dict())

    def _apply_reranker(
        self,
        sqlite_store: Optional[SQLiteStore],
        query: str,
        candidates: List[Dict],
        limit: int,
        semantic_source: bool = False,
    ) -> List[Dict]:
        """Rerank the selected bodies without doing a second, file-wide lookup.

        Records a truthful :class:`RerankDiagnostics` for every exit path so a
        failed or unchanged ordering is never reported as ``succeeded``.
        """
        import time as _time

        from ..indexer.reranker import RerankDiagnostics, RerankOutcome

        provider = self._reranker_type if self._reranker is not None else None

        def _order_key(items):
            # Stable content key (file, line) — compare-only, no text leakage.
            return [(c.get("file"), c.get("line")) for c in items]

        if self._reranker is None:
            self._record_rerank_diagnostics(
                RerankDiagnostics(
                    outcome=RerankOutcome.NOT_CONFIGURED,
                    candidate_count=len(candidates),
                    returned_count=min(len(candidates), limit),
                )
            )
            return candidates[:limit]

        if semantic_source and self._reranker_skips_semantic:
            self._record_rerank_diagnostics(
                RerankDiagnostics(
                    outcome=RerankOutcome.SKIPPED_POLICY,
                    provider=provider,
                    policy=self._reranker_type,
                    candidate_count=len(candidates),
                    returned_count=min(len(candidates), limit),
                )
            )
            return candidates[:limit]

        # Exclude paths with penalty >= 1.0 (benchmark/coverage noise files).
        filtered = [c for c in candidates if _path_score_penalty(c.get("file", "")) < 1.0]
        if not filtered:
            filtered = candidates
        binding = getattr(sqlite_store, "registry_binding", None)
        if binding is not None:
            generation = hashlib.sha256(
                json.dumps(binding, sort_keys=True, default=str).encode()
            ).hexdigest()
            for candidate in filtered:
                candidate["_rerank_generation"] = generation

        # Reset any stale fallback signal before the attempt.
        if hasattr(self._reranker, "last_fallback"):
            self._reranker.last_fallback = None

        note_model_call()
        _start = _time.perf_counter()
        try:
            reranked = self._reranker.rerank(query, filtered, limit)[:limit]
        except Exception as e:
            duration_ms = (_time.perf_counter() - _start) * 1000.0
            logger.warning(
                "_apply_reranker failed, returning original order: %s",
                redact_secrets(str(type(e).__name__)),
            )
            self._record_rerank_diagnostics(
                RerankDiagnostics(
                    outcome=RerankOutcome.FAILED,
                    provider=provider,
                    candidate_count=len(filtered),
                    returned_count=min(len(candidates), limit),
                    duration_ms=duration_ms,
                    error=redact_secrets(str(e)),
                )
            )
            return candidates[:limit]

        duration_ms = (_time.perf_counter() - _start) * 1000.0
        reordered = _order_key(reranked) != _order_key(filtered[: len(reranked)])

        # A reranker MAY publish a fallback signal (provider names only).
        fallback = getattr(self._reranker, "last_fallback", None)
        if fallback is not None:
            self._record_rerank_diagnostics(
                RerankDiagnostics(
                    outcome=RerankOutcome.FALLBACK_APPLIED,
                    provider=provider,
                    failed_provider=getattr(fallback, "failed_provider", None),
                    fallback_provider=getattr(fallback, "fallback_provider", None),
                    candidate_count=len(filtered),
                    returned_count=len(reranked),
                    reordered=reordered,
                    duration_ms=duration_ms,
                )
            )
            return reranked

        # A sync reranker MAY swallow a provider failure and return the original
        # order while surfacing the reason via `last_error`. That is a FAILED
        # outcome, NOT a no-op ATTEMPTED — otherwise a masked failure masquerades
        # as a benign unchanged ordering.
        last_error = getattr(self._reranker, "last_error", None)
        if last_error is not None:
            self._record_rerank_diagnostics(
                RerankDiagnostics(
                    outcome=RerankOutcome.FAILED,
                    provider=provider,
                    candidate_count=len(filtered),
                    returned_count=min(len(candidates), limit),
                    reordered=False,
                    duration_ms=duration_ms,
                    error=redact_secrets(str(last_error)),
                )
            )
            return candidates[:limit]

        outcome = RerankOutcome.SUCCEEDED if reordered else RerankOutcome.ATTEMPTED
        self._record_rerank_diagnostics(
            RerankDiagnostics(
                outcome=outcome,
                provider=provider,
                candidate_count=len(filtered),
                returned_count=len(reranked),
                reordered=reordered,
                duration_ms=duration_ms,
            )
        )
        return reranked

    def _is_registered_context(self, ctx: RepoContext) -> bool:
        entry = getattr(ctx, "registry_entry", None)
        if entry is None:
            return False
        return isinstance(getattr(entry, "path", None), (str, Path))

    @staticmethod
    def _input_path(ctx: RepoContext, path: Union[str, Path]) -> Path:
        path = Path(path).absolute()
        if ctx.staging:
            canonical_root = Path(ctx.registry_entry.path).resolve()
            if path.is_relative_to(canonical_root) and not path.is_relative_to(ctx.workspace_root):
                path = ctx.workspace_root / path.relative_to(canonical_root)
        return path

    def _get_semantic_indexer(self, ctx: RepoContext) -> Optional[SemanticIndexer]:
        """Return the resource borrowed by this operation, never an unscoped owner."""
        borrowed = _semantic_borrower.get()
        if borrowed is not None and borrowed[:2] == (id(self), id(ctx)):
            return borrowed[2]
        if not getattr(self, "_semantic_enabled", True):
            return None
        if self._semantic_registry is not None or self._is_registered_context(ctx):
            raise RuntimeError("Semantic access requires a scoped generation lease")
        return self._semantic_indexer_fallback

    @contextmanager
    def _semantic_lease(self, ctx: RepoContext):
        borrowed = _semantic_borrower.get()
        if borrowed is not None and borrowed[:2] == (id(self), id(ctx)):
            yield borrowed[2]
            return
        with ExitStack() as resources:
            indexer = failure = None
            if (
                getattr(self, "_semantic_enabled", False)
                and getattr(ctx, "text_only", False) is not True
            ):
                try:
                    if self._semantic_registry is not None:
                        indexer = resources.enter_context(
                            self._semantic_registry.lease(ctx.repo_id, ctx=ctx)
                        )
                    elif self._is_registered_context(ctx):
                        raise RuntimeError("Registered semantic generation owner is unavailable")
                    else:
                        indexer = self._semantic_indexer_fallback
                except Exception as exc:
                    if getattr(ctx, "staging", False):
                        raise
                    logger.warning("Semantic generation unavailable (%s)", loggable_failure(exc))
                    # Only our own text, and no frames that keep a half-built index alive.
                    failure = own_refusal(exc)
            token = _semantic_borrower.set((id(self), id(ctx), indexer, failure))
            try:
                yield indexer
            finally:
                _semantic_borrower.reset(token)

    def _sqlite_repository_id(self, ctx: RepoContext) -> int:
        repo_info = ctx.registry_entry
        raw_path = getattr(repo_info, "path", None) if repo_info is not None else None
        if not isinstance(raw_path, (str, Path)):
            raw_path = ctx.workspace_root
        repo_path = Path(raw_path)
        repo_name = getattr(repo_info, "name", None) if repo_info is not None else None
        metadata = {"repo_id": ctx.repo_id}
        return ctx.sqlite_store.ensure_repository_row(repo_path, name=repo_name, metadata=metadata)

    def _graph_key(self, ctx: RepoContext) -> str:
        root = Path(ctx.workspace_root).expanduser().resolve()
        generation = hashlib.sha256(
            json.dumps(
                index_generation_key(ctx.sqlite_store, ctx.registry_entry),
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest()
        owner = getattr(ctx.registry_entry, "registration_id", None)
        logical_generation = getattr(ctx.registry_entry, "index_generation", None)
        return f"{ctx.repo_id}:{owner}:{logical_generation}:{root}:{generation}"

    @_semantic_operation
    def get_runtime_feature_status(self, ctx: RepoContext) -> Dict[str, Dict[str, Any]]:
        semantic_reason = None
        semantic_available = False
        if not self._semantic_enabled:
            semantic_reason = "semantic_search_disabled"
        elif self._get_semantic_indexer(ctx) is None:
            semantic_reason = "semantic_indexer_unavailable"
        else:
            semantic_available = True

        graph_state = self._graph_state.get(self._graph_key(ctx))
        graph_available = bool(graph_state and graph_state.analyzer and graph_state.selector)

        return {
            "lexical": {"status": "available" if ctx.sqlite_store else "unavailable"},
            "semantic": {
                "status": "available" if semantic_available else "unavailable",
                "reason": semantic_reason,
            },
            "graph": {
                "status": "available" if graph_available else "unavailable",
                "reason": None if graph_available else "graph_not_initialized",
            },
            "plugins": {
                "status": "available",
                "loaded": self._managed_plugin_count(ctx.repo_id),
            },
            "cross_repo": {
                "status": "available" if self._cross_repo_coordinator else "unavailable",
                "reason": None if self._cross_repo_coordinator else "cross_repo_disabled",
            },
        }

    def evict_repository_state(
        self, repo_id: str, repo_root: Optional[Union[str, Path]] = None, *, expected_owner=None
    ) -> Dict[str, int]:
        evicted = {"file_cache": 0, "graph": 0, "plugins": 0, "semantic": 0}
        root: Optional[Path] = Path(repo_root).expanduser().resolve() if repo_root else None
        with self._file_cache_lock:
            # The legacy path cache has no owner binding. Owner-scoped retirement
            # leaves these advisory entries alone; destination hashes gate reuse.
            for key in list(self._file_cache.keys()) if expected_owner is None else []:
                try:
                    path = Path(key).expanduser().resolve()
                    if root is not None and not path.is_relative_to(root):
                        continue
                except Exception:
                    if root is not None:
                        continue
                self._file_cache.pop(key, None)
                evicted["file_cache"] += 1
        graph_prefix = f"{repo_id}:"
        if expected_owner is not None:
            graph_prefix += (
                f"{getattr(expected_owner, 'registration_id', None)}:"
                f"{getattr(expected_owner, 'index_generation', None)}:"
            )
        for key in list(self._graph_state.keys()):
            if key.startswith(graph_prefix):
                self._graph_state.pop(key, None)
                evicted["graph"] += 1
        if expected_owner is None and hasattr(self._plugin_set_registry, "evict"):
            try:
                self._plugin_set_registry.evict(repo_id)
                evicted["plugins"] = 1
            except Exception as exc:
                logger.warning("Plugin eviction failed for %s: %s", repo_id, type(exc).__name__)
        if self._semantic_registry is not None and hasattr(self._semantic_registry, "evict"):
            evicted["semantic"] = (
                1 if self._semantic_registry.evict(repo_id, expected_owner=expected_owner) else 0
            )
        return evicted

    def release_staged_plugin_workers(self, repo_id: str) -> bool:
        """Close a repository's plugin workers after a staged build retires.

        Workers index the disposable staging copy, and their in-memory per-file
        state is keyed by staging paths that disappear with the stage, so it
        would otherwise grow with every rebuild (Consiliency/Code-Index-MCP#114).
        Callers invoke this while queries are fenced; workers restart lazily.
        """
        evict = getattr(self._plugin_set_registry, "evict", None)
        if not callable(evict):
            return False
        try:
            evict(repo_id)
        except Exception as exc:
            logger.warning("Plugin worker release failed for %s: %s", repo_id, type(exc).__name__)
            return False
        return True

    @staticmethod
    def _role_hit(root: Path, item: Dict) -> RankedHit:
        """Project selected evidence only. Never open paths or fetch a file's first chunk."""
        path = Path(item["file"])
        if path.is_absolute():
            path = path.relative_to(root)
        line = item.get("line") or 1
        return RankedHit(
            file_path=path.as_posix(),
            start_line=line,
            end_line=item.get("line_end") or line,
            column=0,
            snippet=item.get("snippet") or item.get("symbol") or "",
            match_type="exact",
            score=item.get("score", 0.0),
            context=path.as_posix(),
        )

    def _rank_role_hits(
        self,
        ctx: RepoContext,
        query: str,
        candidates: List[Dict],
        baseline: List[Dict],
        ranking: RoleRanking,
        request: RoleRequest,
    ) -> List[Dict]:
        """Map a complete permutation back to original dictionaries, preserving the tail."""
        from ..indexer.reranker import RerankOutcome, RoleDecisionReranker, SyncRerankerAdapter

        started = time.monotonic()
        # Leave room to return a policy timeout and snapshot the attempted count.
        margin = min(0.005, max(0.0, ranking.deadline - started) / 10)
        ranker = RoleDecisionReranker(replace(ranking, deadline=ranking.deadline - margin))
        output = baseline
        try:
            hits = [
                self._role_hit(ctx.workspace_root, item) for item in candidates[:ROLE_PREFIX_LIMIT]
            ]
            if time.monotonic() >= ranking.deadline:
                raise TimeoutError
            adapter = SyncRerankerAdapter(ranker, deadline=ranking.deadline)
            note_model_call()
            result = adapter.rerank(query, hits, len(hits))
            diag = ranker.diagnostics
            if time.monotonic() >= ranking.deadline:
                raise TimeoutError
            indices = [item.original_rank for item in result.data.results]
            if sorted(indices) != list(range(len(hits))):
                raise ValueError("invalid_permutation")
            if ranking.mode is DecisionMode.ENFORCE and (not diag.error or diag.fallback_provider):
                output = [candidates[i] for i in indices] + candidates[len(hits) :]
        except (Exception, asyncio.CancelledError) as exc:
            # The isolated worker may still be unwinding a cancellation. Publish
            # a separate snapshot and forbid it from starting another batch.
            attempts = ranker.close_attempts()
            diag = replace(
                ranker.diagnostics,
                attempted_count=attempts,
                provider="jev" if attempts else None,
                failed_provider="jev" if attempts else None,
                fallback_provider=None,
            )
            if isinstance(exc, asyncio.CancelledError):
                diag.error = "cancelled"
            else:
                diag.error = "timeout" if isinstance(exc, TimeoutError) else "unavailable"
            diag.outcome = RerankOutcome.FAILED
            diag.reordered = False
        diag.returned_count = len(output)
        diag.duration_ms = round((time.monotonic() - started) * 1000, 2)
        request.diagnostics = diag.to_dict()
        self._record_rerank_diagnostics(diag)
        return output

    @staticmethod
    def _with_source_metadata(
        sqlite_store: SQLiteStore, item: Dict, *, selected: tuple[int, str]
    ) -> Dict:
        """A failed optional read must preserve the hit and the rest of the ranking."""
        try:
            line = int(item.get("line") or 1)
            chunk = sqlite_store.find_chunk_at_line(item["file"], line, selected=selected)
            if not chunk or (chunk["chunk_start"], chunk["chunk_end"]) != (line, item["line_end"]):
                return item
            metadata = extract_matching_source_metadata(chunk.get("metadata"))
        except Exception as exc:
            # This covers only enrichment. Cancellation and the service's
            # independent generation recheck still govern the entire query.
            record_handled_error(__name__, exc)
            return item
        return {**item, "source_metadata": metadata} if metadata is not None else item

    def _expand_role_symbols(
        self,
        ctx: RepoContext,
        store: SQLiteStore,
        identifier: str,
        limit: int,
        symbols: List[Dict],
        ranking: RoleRanking,
        include_source_metadata: bool,
    ) -> tuple[List[Dict], str | None]:
        """Keep all optional reads off the caller and discard unfinished expansion."""
        # Ineligible requests must not queue behind a saturated worker pool.
        reason: str | None = None

        def stopped() -> bool:
            nonlocal reason
            reason = reason or ranking.enrichment_stop_reason()
            return reason is not None

        def expand() -> List[Dict]:
            hits = list(symbols)
            excluded: Dict[Path, set[tuple[int, int]]] = {}
            for hit in symbols:
                path = Path(hit["file"])
                excluded.setdefault(path, set()).add((hit["line"], hit["line_end"] or hit["line"]))
            for row in self._scored_lexical_rows(ctx, store, identifier, limit):
                if stopped():
                    return symbols
                path = row.get("filepath") or row.get("file_path", "")
                if not path:
                    continue
                spans = excluded.setdefault(Path(path), set())
                reference = row.get("file_id", path)
                try:
                    matches = store.find_identifier_chunks(
                        reference,
                        identifier,
                        spans,
                        limit - len(hits),
                        file_path=path,
                        unchunked_content=row.get("content"),
                        matched_rowid=row.get("_fts_rowid"),
                        stopped=stopped,
                    )
                except Exception as exc:
                    record_handled_error(__name__, exc)
                    continue
                for match in matches:
                    selected = match.pop("_selected_chunk", None)
                    span = (match["line"], match["line_end"])
                    spans.add(span)
                    hit = dict(file=path, score=row["score"], language=row.get("language"), **match)
                    if (
                        selected
                        and include_source_metadata
                        and ranking.mode is DecisionMode.ENFORCE
                    ):
                        if stopped():
                            return symbols
                        hit = self._with_source_metadata(store, hit, selected=selected)
                    hits.append(hit)
                if len(hits) == limit:
                    break
            return hits

        try:
            if stopped():
                return symbols, reason
            hits = run_role_read(expand, ranking.deadline)
        except TimeoutError:
            return symbols, "timeout"
        except Exception as exc:
            record_handled_error(__name__, exc)
            return symbols, "unavailable"
        return (symbols, reason) if reason else (hits, None)

    def search(
        self,
        ctx: RepoContext,
        query: str,
        semantic: bool = False,
        fuzzy: bool = False,
        limit: int = 20,
        source_type: Optional[str] = None,
        friction_categories: Optional[List[str]] = None,
        history_labels: Optional[List[str]] = None,
        history_repos: Optional[List[str]] = None,
        include_source_metadata: bool = False,
        role: Role | None = None,
        role_request: RoleRequest | None = None,
    ) -> Iterable[SearchResult]:
        """Search for code and documentation scoped to ctx.repo_id."""
        _hp_t0 = time.perf_counter()
        start_time = time.time()
        sqlite_store = ctx.sqlite_store
        filtered = bool(source_type or friction_categories or history_labels or history_repos)
        validate_search_mode(semantic=semantic, fuzzy=fuzzy, filtered=filtered)
        if (source_type == "friction" or friction_categories) and (
            source_type == "history" or history_labels or history_repos
        ):
            raise SearchRequestError(
                "unsupported_search_filters", "Search friction and history sources separately."
            )
        filters = {}
        if filtered:
            filters = {
                "source_type": source_type
                or ("history" if history_labels or history_repos else "friction"),
                "friction_categories": friction_categories,
                "history_labels": history_labels,
                "history_repos": history_repos,
            }
        ranking = None
        if role is not None:
            role_request = role_request or RoleRequest()
            mode = role_decision_mode()
            if (
                semantic
                or fuzzy
                or source_type
                or friction_categories
                or history_labels
                or history_repos
                or not sqlite_store
                or self._reranker_type != "role-decision"
            ):
                role_request.skip("unsupported_role")
            elif mode is DecisionMode.OFF:
                role_request.skip("off")
            else:
                try:
                    seconds = float(
                        os.getenv("MCP_RERANK_TIMEOUT_S", str(_DEFAULT_RERANK_TIMEOUT_S))
                    )
                except ValueError:
                    seconds = _DEFAULT_RERANK_TIMEOUT_S
                if not math.isfinite(seconds):
                    seconds = 0.0
                ranking = RoleRanking(
                    role,
                    mode,
                    min(role_request.deadline, time.monotonic() + seconds),
                    role_request.cancel_check,
                    self._role_fixture,
                )

        try:
            if semantic:
                with self._semantic_lease(ctx):
                    indexer = self._get_semantic_indexer(ctx)
                    if indexer is not None:
                        try:
                            results = self._semantic_matches(
                                ctx, indexer, query, limit, filters, include_source_metadata
                            )
                        except SemanticSearchFailure:
                            raise
                        except Exception as exc:
                            raise SemanticSearchFailure(
                                f"Semantic search failed: {loggable_failure(exc)}",
                                profile_id=getattr(
                                    getattr(indexer, "semantic_profile", None), "profile_id", None
                                ),
                                collection_name=getattr(indexer, "collection", None),
                            ) from exc
                        yield from results
                        self._operation_stats["searches"] += 1
                        self._operation_stats["total_time"] += time.time() - start_time
                        return
                    if filtered or sqlite_store or self._is_registered_context(ctx):
                        borrowed = _semantic_borrower.get()
                        cause = borrowed[3] if borrowed else None
                        raise SemanticSearchFailure(
                            "Semantic search indexer is unavailable"
                        ) from cause

            if (filtered or fuzzy) and not sqlite_store:
                raise RuntimeError("SQLite search store is unavailable")
            # Fuzzy (trigram) path for misspelled queries
            if fuzzy and sqlite_store:
                logger.info("Using fuzzy trigram search (query_chars=%d)", len(query or ""))
                yield from GenerationFuzzy(sqlite_store, ctx.workspace_root).search(query, limit)
                self._operation_stats["searches"] += 1
                self._operation_stats["total_time"] += time.time() - start_time
                return

            if sqlite_store:
                matches = self._lexical_matches(
                    sqlite_store,
                    query,
                    limit,
                    filters,
                    include_source_metadata,
                    ctx=ctx,
                    ranking=ranking,
                    role_request=role_request,
                )
                if matches or filtered:
                    yield from matches
                    self._operation_stats["searches"] += 1
                    self._operation_stats["total_time"] += time.time() - start_time
                    return
                if ranking is not None and role_request is not None:
                    role_request.skip("unsupported_role")

            # Only unfiltered misses and legacy plugin-only contexts reach this path.
            repo_plugins = self._plugin_set_registry.plugins_for(ctx.repo_id)
            # Files outside MCP_ALLOWED_ROOTS are dropped below, before the final limit.
            plugin_limit = max(limit, MAX_CANDIDATES) if configured_roots() else limit
            # Detect if this is a document query
            is_doc_query = self._is_document_query(query)

            # Expand query if it's a document query
            queries = [query]
            if is_doc_query:
                queries = self._expand_document_query(query)
                logger.info(
                    "Expanded document query (query_chars=%d) to %d variations",
                    len(query or ""),
                    len(queries),
                )
                # Force semantic search for natural language queries
                semantic = True

            if self._enable_advanced and self._aggregator:
                # Use advanced aggregation
                all_results_by_plugin = {}
                opts = {
                    "semantic": semantic,
                    "limit": plugin_limit * 2 if is_doc_query else plugin_limit,
                }

                # Search with all query variations
                for search_query in queries:
                    for plugin in repo_plugins:
                        try:
                            results = list(plugin.search(search_query, opts))
                            if results:
                                if plugin not in all_results_by_plugin:
                                    all_results_by_plugin[plugin] = []
                                all_results_by_plugin[plugin].extend(results)
                        except Exception as e:
                            logger.warning(
                                "Plugin %s search failed (%s)", plugin.lang, type(e).__name__
                            )

                # Deduplicate results per plugin (handle both dict results and SearchResult objects)
                for plugin, results in all_results_by_plugin.items():
                    seen = set()
                    unique_results = []
                    for result in results:
                        if not may_show(hit_path(result), ctx.workspace_root):
                            continue
                        if hasattr(result, "path"):
                            key = f"{result.path}:{getattr(result, 'line', 0)}"
                        else:
                            key = f"{result.get('file', result.get('path', ''))}:{result.get('line', 0)}"
                        if key not in seen:
                            seen.add(key)
                            unique_results.append(result)
                    all_results_by_plugin[plugin] = unique_results

                # Determine if we have plugin SearchResult dicts (have "path"/"name", not "file")
                # vs BM25 dict results (have "file" key). Plugin results bypass the dict-only aggregator.
                first_result = next(
                    (r for results in all_results_by_plugin.values() for r in results), None
                )
                is_search_result_objects = first_result is not None and (
                    hasattr(first_result, "path")  # dataclass
                    or (
                        isinstance(first_result, dict)
                        and "path" in first_result
                        and "file" not in first_result
                    )
                )

                if is_search_result_objects:
                    # Plugin SearchResult objects: flatten and sort by score, bypassing dict-only aggregator
                    all_search_results = []
                    for results in all_results_by_plugin.values():
                        all_search_results.extend(results)
                    all_search_results.sort(key=lambda r: getattr(r, "score", 0), reverse=True)
                    self._operation_stats["searches"] += 1
                    self._operation_stats["total_time"] += time.time() - start_time
                    for r in all_search_results[:limit]:
                        yield r
                else:
                    # BM25/dict results: use full aggregation pipeline
                    # Configure aggregator for document queries
                    if is_doc_query and self._enable_advanced:
                        doc_criteria = RankingCriteria(
                            relevance_weight=0.5,
                            confidence_weight=0.2,
                            frequency_weight=0.2,
                            recency_weight=0.1,
                            prefer_exact_matches=False,
                            boost_multiple_sources=True,
                            boost_common_extensions=True,
                        )
                        self._aggregator.configure(ranking_criteria=doc_criteria)

                    aggregated_results, stats = self._aggregator.aggregate_search_results(
                        all_results_by_plugin, limit=limit * 2 if is_doc_query else limit
                    )

                    # Adjust ranking for document queries
                    if is_doc_query:
                        aggregated_results = self._adjust_ranking_for_documents(
                            query, aggregated_results
                        )

                    # Apply final limit
                    if limit and len(aggregated_results) > limit:
                        aggregated_results = aggregated_results[:limit]

                    logger.debug(
                        f"Search aggregation stats: {stats.total_results} total, "
                        f"{stats.unique_results} unique, {stats.plugins_used} plugins used, "
                        f"document_query={is_doc_query}"
                    )

                    self._operation_stats["searches"] += 1
                    self._operation_stats["total_time"] += time.time() - start_time

                    # Yield primary results from aggregated results
                    for aggregated in aggregated_results:
                        yield aggregated.primary_result
            else:
                # Fallback to basic search
                # Detect if this is a document query
                is_doc_query = self._is_document_query(query)

                # Expand query if it's a document query
                queries = [query]
                if is_doc_query:
                    queries = self._expand_document_query(query)
                    semantic = True  # Force semantic search for natural language

                opts = {"semantic": semantic, "limit": plugin_limit}
                all_results = []

                # Search with all query variations
                for search_query in queries:
                    for p in repo_plugins:
                        try:
                            for result in p.search(search_query, opts):
                                all_results.append(result)
                        except Exception as e:
                            logger.warning("Plugin %s search failed (%s)", p.lang, type(e).__name__)

                # Attempt gated symbol-definition fallback for the query as a symbol name.
                _sym_def = run_gated_fallback(
                    plugins=repo_plugins,
                    symbol=query,
                    source_ext=self._fallback_extension(ctx, query),
                    timeout_ms=self._fallback_timeout_ms,
                    histogram=self._fallback_histogram,
                )
                if _sym_def is not None:
                    _sym_filepath = (
                        _sym_def.get("defined_in", "") if isinstance(_sym_def, dict) else ""
                    )
                    all_results.append(
                        {
                            "file": _sym_filepath,
                            "line": (_sym_def.get("line", 1) if isinstance(_sym_def, dict) else 1),
                            "snippet": (
                                _sym_def.get("signature", "") if isinstance(_sym_def, dict) else ""
                            ),
                            "score": 1.0,
                            "language": (
                                _sym_def.get("language", "unknown")
                                if isinstance(_sym_def, dict)
                                else "unknown"
                            ),
                        }
                    )

                # Deduplicate results
                seen = set()
                unique_results = []
                for result in all_results:
                    if not may_show(hit_path(result), ctx.workspace_root):
                        continue
                    key = f"{result['file']}:{result['line']}"
                    if key not in seen:
                        seen.add(key)
                        unique_results.append(result)

                # Sort by score if available
                unique_results.sort(key=lambda r: r.get("score", 0.5) or 0.5, reverse=True)

                # Prioritize documentation files for document queries
                if is_doc_query:
                    doc_results = []
                    code_results = []
                    for result in unique_results:
                        if self._is_documentation_file(result.get("file", "")):
                            doc_results.append(result)
                        else:
                            code_results.append(result)
                    unique_results = doc_results + code_results

                # Apply limit
                count = 0
                for result in unique_results:
                    if limit and count >= limit:
                        break
                    yield result
                    count += 1

                self._operation_stats["searches"] += 1
                self._operation_stats["total_time"] += time.time() - start_time

        except Exception as e:
            logger.error(
                "Search failed (query_chars=%d, error=%s)", len(query or ""), loggable_failure(e)
            )
            raise
        finally:
            try:
                from mcp_server.metrics.prometheus_exporter import get_prometheus_exporter

                _hist = get_prometheus_exporter().dispatcher_search_histogram
                if _hist is not None:
                    _hist.observe(time.perf_counter() - _hp_t0)
            except Exception as exc:
                record_handled_error(__name__, exc)
                pass

    @_semantic_operation
    def index_file(
        self,
        ctx: RepoContext,
        path: Path,
        do_semantic: bool = True,
        *,
        predecessor: Predecessor | None = None,
    ) -> IndexResult:
        """Index a single file if it has changed."""
        path = self._input_path(ctx, path)
        if build_walker_filter(ctx.workspace_root)(path):
            return IndexResult(
                IndexResultStatus.ERROR, path, None, None, "Path excluded by repository policy"
            )
        path = path.resolve()

        if not path.exists():
            return IndexResult(
                status=IndexResultStatus.NOT_FOUND,
                path=path,
                observed_hash=None,
                actual_hash=None,
                error="file not found",
            )

        try:
            # Read file content
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                # Try with different encodings
                try:
                    content = path.read_text(encoding="latin-1")
                except Exception as e:
                    logger.error(f"Failed to read {path}: {type(e).__name__}")
                    return IndexResult(
                        status=IndexResultStatus.ERROR,
                        path=path,
                        observed_hash=None,
                        actual_hash=None,
                        error=str(e),
                    )

            # Skip if file hasn't changed since last index
            if not ctx.staging and not self._should_reindex(path, content, ctx.sqlite_store):
                logger.debug(f"Skipping {path} (unchanged)")
                return IndexResult(
                    status=IndexResultStatus.SKIPPED_UNCHANGED,
                    path=path,
                    observed_hash=None,
                    actual_hash=None,
                )

            if do_semantic and predecessor is None:
                predecessor = capture_predecessor(ctx, path)
            bounded_python_shard = self._build_exact_bounded_python_shard(
                path, content, ctx.workspace_root
            )
            with self._file_cache_lock:
                self._file_cache.pop(str(path), None)
            bounded_shell_shard = self._build_exact_bounded_shell_shard(
                path, content, ctx.workspace_root
            )
            bounded_json_shard = self._build_exact_bounded_json_shard(
                path, content, ctx.workspace_root
            )
            bounded_jsonl_shard = self._build_exact_bounded_jsonl_shard(
                path, content, ctx.workspace_root
            )
            if bounded_python_shard is not None:
                plugin_language = "python"
                plugin_lang = "python"
                shard = bounded_python_shard
            elif bounded_shell_shard is not None:
                plugin_language = "plaintext"
                plugin_lang = "plaintext"
                shard = bounded_shell_shard
            elif bounded_json_shard is not None:
                plugin_language = "json"
                plugin_lang = "json"
                shard = bounded_json_shard
            elif bounded_jsonl_shard is not None:
                plugin_language = "plaintext"
                plugin_lang = "plaintext"
                shard = bounded_jsonl_shard
            else:
                # The shared admission predicate decides whether any plugin
                # stores this file, so the walk, incremental sync and the
                # watcher sweep agree on the stored file set (#114, #111).
                admission = _plugin_admission_reason(
                    path,
                    ctx.workspace_root,
                    plugin_supports=self._admission_plugin_supports(ctx.repo_id),
                )
                if admission is not None:
                    raise RuntimeError(not_admitted_error(path, admission))
                # Find the appropriate plugin
                plugin = self._match_plugin(ctx, path)
                plugin_language = get_language_by_extension(path.suffix.lower()) or plugin.language
                plugin_lang = plugin.lang

            # Index the file
            start_time = time.time()
            logger.info(f"Indexing {path} with {plugin_lang} plugin")
            if (
                bounded_python_shard is None
                and bounded_shell_shard is None
                and bounded_json_shard is None
                and bounded_jsonl_shard is None
            ):
                shard = self._plugin_shard(ctx, plugin, path, content)
                grammar_error = self._grammar_unavailable_error(plugin_language)
                if grammar_error is not None:
                    return IndexResult(
                        status=IndexResultStatus.ERROR,
                        path=path,
                        observed_hash=None,
                        actual_hash=None,
                        error=grammar_error,
                        language=plugin_language,
                    )
            try:
                self._persist_index_shard(ctx, path, content, plugin_language, shard)
            except Exception as e:
                logger.error(f"Failed to persist index shard for {path}: {type(e).__name__}")
                return IndexResult(
                    status=IndexResultStatus.ERROR,
                    path=path,
                    observed_hash=None,
                    actual_hash=None,
                    error=f"failed to persist index shard: {e}",
                )

            # Record performance if advanced features enabled
            if (
                self._enable_advanced
                and self._router
                and bounded_python_shard is None
                and bounded_shell_shard is None
                and bounded_json_shard is None
                and bounded_jsonl_shard is None
            ):
                execution_time = time.time() - start_time
                self._router.record_performance(plugin, execution_time)

            self._operation_stats["indexings"] += 1
            self._operation_stats["total_time"] += time.time() - start_time

            logger.info(
                f"Successfully indexed {path}: {len(shard.get('symbols', []))} symbols found"
            )

            # Semantic indexing for incremental single-file updates
            semantic_stats = None
            _sem = self._get_semantic_indexer(ctx)
            if do_semantic and _sem:
                try:
                    semantic_stats = self.rebuild_semantic_for_paths(
                        ctx, [path], **({"predecessor": predecessor} if predecessor else {})
                    )
                except Exception as e:
                    logger.warning(f"Semantic indexing failed for {path}: {loggable_failure(e)}")
                    if ctx.staging and not isinstance(e, sqlite3.Error):
                        # The text rows are already stored: let the staged
                        # build tell this apart from a text failure.
                        semantic_stats = {
                            "semantic_failed": 1,
                            "semantic_stage": "failed",
                            "semantic_error": mismatch_advice(e)
                            or f"Semantic indexing failed ({loggable_failure(e)})",
                        }
                    else:
                        raise RuntimeError("Semantic indexing did not complete") from e

            if semantic_stats and (
                semantic_stats.get("semantic_failed") or semantic_stats.get("semantic_blocked")
            ):
                return IndexResult(
                    IndexResultStatus.ERROR,
                    path,
                    None,
                    None,
                    "Required semantic mutation did not complete",
                    semantic=semantic_stats,
                )
            deletion_error = self._finish_vector_deletions(ctx, path, _sem, semantic_stats)
            if deletion_error:
                return deletion_error
            self._remember_indexed_path(ctx, path, content)

            return IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
                semantic=semantic_stats,
                bounded_path_reason=(shard.get("metadata") or {}).get("bounded_path_reason"),
            )

        except RuntimeError as e:
            grammar_result = self._grammar_unavailable_result(path, e)
            if grammar_result is not None:
                return grammar_result
            # No plugin found for this file type
            logger.debug(f"No plugin for {path}: {type(e).__name__}")
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=path,
                observed_hash=None,
                actual_hash=None,
                error=str(e),
            )
        except Exception as e:
            grammar_result = self._grammar_unavailable_result(path, e)
            if grammar_result is not None:
                return grammar_result
            logger.error(f"Error indexing {path}: {type(e).__name__}")
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=path,
                observed_hash=None,
                actual_hash=None,
                error=str(e),
            )

    def _plugin_shard(
        self, ctx: RepoContext, plugin: IPlugin, path: Path, content: str
    ) -> Dict[str, Any]:
        """Run the plugin; keep the plain text of a file that it cannot parse (#208).

        Only a staged build does so: it lists the file in the degradation marker and
        refuses to publish when a plugin fails too often. Every other failure, and
        any failure outside a staged build, is raised as before.
        """
        try:
            shard = plugin.indexFile(path, content)
        except Exception as exc:
            reason = parse_failure_reason(exc) if ctx.staging is True else None
            if reason is None or self._grammar_unavailable_result(path, exc) is not None:
                raise
            logger.warning("Could not parse %s (%s); keeping its plain text only", path, reason)
            return {"symbols": [], "chunks": [], PARSE_FAILURE_KEY: reason}
        if isinstance(plugin, SandboxedPlugin):
            return cast(Dict[str, Any], shard)
        # What the envelope of a worker does to it, so that both modes store the same (#233).
        return cast(Dict[str, Any], to_jsonable_python(shard))

    def _grammar_unavailable_result(self, path: Path, exc: BaseException) -> Optional[IndexResult]:
        """Report a plugin failure caused by a missing grammar as ``grammar_unavailable``.

        A plugin can fail before the post-parse check runs: the TypeScript
        plugin loads the ``javascript`` and ``tsx`` grammars when it is
        constructed, so a missing one raised an unrelated error for ``.ts``
        files (Consiliency/Code-Index-MCP#117). Files the admission predicate
        rejected keep their ``No plugin for`` error.
        """
        message = str(exc)
        if _NOT_ADMITTED_ERROR.match(message):
            return None
        from mcp_server.utils import grammar_cache

        if isinstance(exc, grammar_cache.GrammarUnavailableError):
            language = exc.language
            error = message
        else:
            language = get_language_by_extension(path.suffix.lower())
            error = self._grammar_unavailable_error(language)
            if error is None:
                return None
        return IndexResult(
            status=IndexResultStatus.ERROR,
            path=path,
            observed_hash=None,
            actual_hash=None,
            error=error,
            language=language,
        )

    def _build_exact_bounded_json_shard(
        self, path: Path, content: str, workspace_root: Path
    ) -> Optional[Dict[str, Any]]:
        if path.suffix.lower() != ".json":
            return None
        bounded_path_reason = GenericTreeSitterPlugin.exact_bounded_json_reason(
            path, workspace_root
        )
        if bounded_path_reason is None:
            return None
        return {
            "symbols": [],
            "chunks": [],
            "metadata": {
                "bounded_chunk_path": True,
                "bounded_path_reason": bounded_path_reason,
            },
        }

    def _build_exact_bounded_jsonl_shard(
        self, path: Path, content: str, workspace_root: Path
    ) -> Optional[Dict[str, Any]]:
        if path.suffix.lower() != ".jsonl":
            return None
        bounded_path_reason = GenericTreeSitterPlugin.exact_bounded_jsonl_reason(
            path, workspace_root
        )
        if bounded_path_reason is None:
            return None
        return {
            "symbols": [],
            "chunks": [],
            "metadata": {
                "bounded_chunk_path": True,
                "bounded_path_reason": bounded_path_reason,
            },
        }

    def _build_exact_bounded_python_shard(
        self, path: Path, content: str, workspace_root: Path
    ) -> Optional[Dict[str, Any]]:
        if path.suffix.lower() != ".py":
            return None
        bounded_path_reason = exact_bounded_reason(path, workspace_root)
        if bounded_path_reason is None:
            return None

        symbols = []
        try:
            tree = ast.parse(content)
        except SyntaxError:
            tree = None
        if tree is not None:
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(
                        {
                            "symbol": node.name,
                            "kind": "function",
                            "signature": f"def {node.name}(...):",
                            "line": node.lineno,
                            "span": (node.lineno, getattr(node, "end_lineno", node.lineno)),
                        }
                    )
                    continue
                if not isinstance(node, ast.ClassDef):
                    continue
                symbols.append(
                    {
                        "symbol": node.name,
                        "kind": "class",
                        "signature": f"class {node.name}:",
                        "line": node.lineno,
                        "span": (node.lineno, getattr(node, "end_lineno", node.lineno)),
                    }
                )
                for child in node.body:
                    if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    symbols.append(
                        {
                            "symbol": child.name,
                            "kind": "method",
                            "metadata": {
                                "parent_class": node.name,
                                "qualified_name": f"{node.name}.{child.name}",
                            },
                            "signature": f"def {child.name}(...):",
                            "line": child.lineno,
                            "span": (child.lineno, getattr(child, "end_lineno", child.lineno)),
                        }
                    )

        return {
            "symbols": symbols,
            "chunks": [],
            "metadata": {
                "bounded_chunk_path": True,
                "bounded_path_reason": bounded_path_reason,
            },
        }

    def _build_exact_bounded_shell_shard(
        self, path: Path, content: str, workspace_root: Path
    ) -> Optional[Dict[str, Any]]:
        if path.suffix.lower() not in {".sh", ".bash", ".zsh"}:
            return None
        bounded_path_reason = exact_bounded_reason(path, workspace_root)
        if bounded_path_reason is None:
            return None

        symbols = []
        for line_number, raw_line in enumerate(content.splitlines(), start=1):
            line = raw_line.strip()
            if "preflight_env" not in line:
                continue
            symbols.append(
                {
                    "symbol": "preflight_env",
                    "kind": "command",
                    "signature": raw_line.strip(),
                    "line": line_number,
                    "span": (line_number, line_number),
                }
            )
            break

        return {
            "symbols": symbols,
            "chunks": [],
            "metadata": {
                "bounded_chunk_path": True,
                "bounded_path_reason": bounded_path_reason,
            },
        }

    @_semantic_operation
    def index_file_guarded(self, ctx: RepoContext, path: Path, expected_hash: str) -> IndexResult:
        """TOCTOU-guarded index: re-hashes immediately before plugin write.

        If the file hash at dispatch time differs from expected_hash, the file
        was modified between watcher observation and dispatch; skip indexing.
        """
        path = self._input_path(ctx, path)
        if build_walker_filter(ctx.workspace_root)(path):
            return IndexResult(
                IndexResultStatus.ERROR,
                path,
                expected_hash,
                None,
                "Path excluded by repository policy",
            )
        path = path.resolve()

        if not path.exists():
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=path,
                observed_hash=expected_hash,
                actual_hash=None,
                error="file not found",
            )

        try:
            actual_hash = self._hash_file_bytes(path)
        except OSError as e:
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=path,
                observed_hash=expected_hash,
                actual_hash=None,
                error=str(e),
            )

        if actual_hash != expected_hash:
            logger.warning(
                "dispatcher.index.toctou_skipped: file drifted before dispatch",
                extra={"path": str(path), "observed": expected_hash, "actual": actual_hash},
            )
            return IndexResult(
                status=IndexResultStatus.SKIPPED_TOCTOU,
                path=path,
                observed_hash=expected_hash,
                actual_hash=actual_hash,
            )

        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            try:
                content = path.read_text(encoding="latin-1")
            except Exception as e:
                return IndexResult(
                    status=IndexResultStatus.ERROR,
                    path=path,
                    observed_hash=expected_hash,
                    actual_hash=actual_hash,
                    error=str(e),
                )

        if not ctx.staging and not self._should_reindex(path, content, ctx.sqlite_store):
            return IndexResult(
                status=IndexResultStatus.SKIPPED_UNCHANGED,
                path=path,
                observed_hash=expected_hash,
                actual_hash=actual_hash,
            )

        with self._file_cache_lock:
            self._file_cache.pop(str(path), None)
        try:
            plugin = self._match_plugin(ctx, path)
        except RuntimeError as e:
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=path,
                observed_hash=expected_hash,
                actual_hash=actual_hash,
                error=str(e),
            )

        try:
            start_time = time.time()
            logger.info(f"Indexing {path} with {plugin.lang} plugin (guarded)")
            shard = self._plugin_shard(ctx, plugin, path, content)
            language = get_language_by_extension(path.suffix.lower()) or plugin.language
            grammar_error = self._grammar_unavailable_error(language)
            if grammar_error is not None:
                return IndexResult(
                    status=IndexResultStatus.ERROR,
                    path=path,
                    observed_hash=expected_hash,
                    actual_hash=actual_hash,
                    error=grammar_error,
                    language=language,
                )
            try:
                self._persist_index_shard(ctx, path, content, language, shard)
            except Exception as e:
                return IndexResult(
                    status=IndexResultStatus.ERROR,
                    path=path,
                    observed_hash=expected_hash,
                    actual_hash=actual_hash,
                    error=f"failed to persist index shard: {e}",
                )

            if self._enable_advanced and self._router:
                self._router.record_performance(plugin, time.time() - start_time)

            self._operation_stats["indexings"] += 1
            self._operation_stats["total_time"] += time.time() - start_time

            semantic_stats = None
            _sem = self._get_semantic_indexer(ctx)
            if _sem:
                try:
                    semantic_stats = self.rebuild_semantic_for_paths(ctx, [path])
                except Exception as e:
                    logger.warning(f"Semantic indexing failed for {path}: {loggable_failure(e)}")
                    raise RuntimeError("Semantic indexing did not complete") from e

            if semantic_stats and (
                semantic_stats.get("semantic_failed") or semantic_stats.get("semantic_blocked")
            ):
                return IndexResult(
                    IndexResultStatus.ERROR,
                    path,
                    expected_hash,
                    actual_hash,
                    "Required semantic mutation did not complete",
                    semantic=semantic_stats,
                )
            self._require_pending_vector_deletions_drained(ctx, _sem)
            self._remember_indexed_path(ctx, path, content)

            return IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=expected_hash,
                actual_hash=actual_hash,
                semantic=semantic_stats,
            )
        except Exception as e:
            logger.error(f"Error in guarded indexing of {path}: {type(e).__name__}")
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=path,
                observed_hash=expected_hash,
                actual_hash=actual_hash,
                error=str(e),
            )

    def get_semantic_summary_contract(self, ctx: RepoContext) -> Optional[Dict[str, Any]]:
        """Return the active summary fingerprint contract for strict semantic rebuilds."""
        active_store = getattr(ctx, "sqlite_store", None)
        if active_store is None:
            return None

        from ..indexing.summarization import ComprehensiveChunkWriter

        settings = reload_settings()
        profile_id = settings.get_semantic_default_profile()
        summarization_config = settings.get_profile_summarization_config(profile_id)
        summarization_config["profile_id"] = profile_id
        writer = ComprehensiveChunkWriter(
            db_path=active_store.db_path,
            qdrant_client=None,
            summarization_config=summarization_config,
        )
        return {
            "profile_id": summarization_config.get("profile_id"),
            "prompt_fingerprint": writer._prompt_fingerprint(),
        }

    @_semantic_operation
    def rebuild_semantic_for_paths(
        self,
        ctx: RepoContext,
        paths: List[Path],
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        *,
        predecessor: Predecessor | None = None,
    ) -> Dict[str, Any]:
        """Run the summary-first strict semantic pipeline for selected files."""
        work = SummaryWork()
        stats: Dict[str, Any] = {
            "summary_work": work.to_dict(),
            "summaries_committed": 0,
            "summaries_written": 0,
            "summary_chunks_attempted": 0,
            "summary_missing_chunks": 0,
            "summary_passes": 0,
            "summary_remaining_chunks": 0,
            "summary_scope_drained": True,
            "summary_continuation_required": False,
            "summary_call_timed_out": False,
            "summary_call_file_path": None,
            "summary_call_chunk_ids": [],
            "summary_call_timeout_seconds": None,
            "semantic_indexed": 0,
            "semantic_failed": 0,
            "semantic_skipped": 0,
            "semantic_blocked": 0,
            "semantic_stage": "not_run",
        }
        normalized_paths = [Path(path).resolve() for path in paths if Path(path).exists()]
        if not normalized_paths:
            stats["semantic_stage"] = "skipped"
            return stats

        def emit_progress(stage: str, stage_family: str, blocker_source: str) -> None:
            if progress_callback is None:
                return
            progress_callback(
                {
                    "stage": stage,
                    "summary_work": work.to_dict(),
                    "summaries_committed": stats["summaries_committed"],
                    "stage_family": stage_family,
                    "blocker_source": blocker_source,
                    "semantic_stage": stats.get("semantic_stage"),
                    "last_progress_path": None,
                    "in_flight_path": None,
                    "summary_call_timed_out": stats.get("summary_call_timed_out", False),
                    "summary_call_file_path": stats.get("summary_call_file_path"),
                    "summary_call_chunk_ids": list(stats.get("summary_call_chunk_ids", []) or []),
                    "summary_call_timeout_seconds": stats.get("summary_call_timeout_seconds"),
                }
            )

        _sem = self._get_semantic_indexer(ctx)
        active_store = getattr(ctx, "sqlite_store", None)
        if _sem is None or active_store is None:
            stats["semantic_stage"] = "skipped"
            stats["semantic_skipped"] = len(normalized_paths)
            return stats
        if ctx.staging is True:
            begin_semantic_work(Path(ctx.registry_entry.path))

        from ..indexing.summarization import ComprehensiveChunkWriter
        from ..setup.semantic_preflight import (
            bootstrap_active_profile_collection,
            run_semantic_preflight,
            summarize_collection_bootstrap,
        )

        def cancelled() -> Dict[str, Any]:
            missing = self._count_missing_summaries_for_paths(ctx, normalized_paths)
            stats.update(
                summary_missing_chunks=missing,
                summary_remaining_chunks=missing,
                summary_scope_drained=missing == 0,
                semantic_stage="cancelled",
                semantic_blocked=len(normalized_paths),
                cancelled=True,
            )
            emit_progress("cancelled", "semantic_closeout", "summary_call_shutdown")
            return stats

        def fenced() -> Dict[str, Any]:
            # Never infer a commit from the replacement's coverage, even when
            # it contains all the same rows as the admitted generation.
            if Path(active_store.db_path).is_file():
                try:
                    missing = self._count_missing_summaries_for_paths(ctx, normalized_paths)
                    stats["summary_missing_chunks"] = stats["summary_remaining_chunks"] = missing
                except OSError, sqlite3.Error, RuntimeError:
                    pass
            stats.update(
                summary_scope_drained=False,
                semantic_stage="blocked_summary_generation",
                semantic_blocked=len(normalized_paths),
                semantic_error="Index generation changed during semantic closeout",
            )
            emit_progress("blocked_summary_generation", "semantic_closeout", "semantic_closeout")
            return stats

        if predecessor and (
            len(normalized_paths) != 1 or predecessor.path != str(normalized_paths[0])
        ):
            predecessor = None
        # Bind every file-backed closeout, even when decisions are disabled.
        guarded = predecessor is not None or Path(active_store.db_path).is_file()
        admitted = None
        try:
            if guarded:
                admitted = predecessor.generation if predecessor else generation(ctx)
        except OSError:
            return fenced()

        def generation_current() -> bool:
            if admitted is None:
                return True
            try:
                # The context is a snapshot. Revalidate registered ownership too.
                if self._semantic_registry is not None:
                    self._semantic_registry._resolve(ctx.repo_id, ctx)
                return generation(ctx) == admitted
            except KeyError, OSError, RuntimeError, ValueError:
                return False

        if not generation_current():
            return fenced()
        settings = reload_settings()
        profile_id = settings.get_semantic_default_profile()
        summarization_config = settings.get_profile_summarization_config(profile_id)
        summarization_config["profile_id"] = profile_id
        writer = ComprehensiveChunkWriter(
            db_path=active_store.db_path,
            qdrant_client=None,
            summarization_config=summarization_config,
        )
        if guarded:
            writer.generation_current = generation_current
            writer.predecessor = predecessor
        semantic_stage_timeout_seconds = get_semantic_stage_timeout_seconds() or max(
            60, settings.semantic_preflight_timeout_seconds * 12
        )
        deadline = time.monotonic() + semantic_stage_timeout_seconds
        stage_limit_message = (
            f"Semantic stage reached its {semantic_stage_timeout_seconds:g}-second time limit; "
            "set SEMANTIC_STAGE_TIMEOUT_SECONDS to a higher value and run the build again"
        )
        # Passes and recovery share one budget, including time outside the writer.
        summary_limit = min(512, max(64, len(normalized_paths)))
        min_summary_limit = 1
        # SEMANTIC_SUMMARY_PASS_BUDGET: None (env 0) lets a large first build drain.
        max_summary_passes = (
            get_semantic_summary_pass_budget() if len(normalized_paths) > 1 else None
        )
        remaining_missing = self._count_missing_summaries_for_paths(ctx, normalized_paths)
        summary_missing_ids: List[str] = []
        previous_missing = remaining_missing
        plateau_passes = 0
        if remaining_missing > 0:
            emit_progress(
                "summary_shutdown_started",
                "summary_shutdown",
                "summary_call_shutdown",
            )

        def expired() -> bool:
            return time.monotonic() >= deadline

        def stage_timeout() -> Dict[str, Any]:
            missing = self._count_missing_summaries_for_paths(ctx, normalized_paths)
            stats.update(
                summary_missing_chunks=missing,
                summary_remaining_chunks=missing,
                summary_scope_drained=missing == 0,
                summary_call_timed_out=True,
                summary_call_timeout_seconds=semantic_stage_timeout_seconds,
                semantic_stage="blocked_summary_timeout",
                semantic_blocked=len(normalized_paths),
                semantic_error=(
                    stage_limit_message
                    + (f". {missing} chunks still require summaries" if missing else "")
                    if expired()
                    else "Summary call timed out before strict semantic indexing"
                ),
            )
            if summary_missing_ids:
                stats["summary_missing_chunk_ids"] = sorted(set(summary_missing_ids))
            emit_progress("blocked_summary_timeout", "semantic_closeout", "summary_call_shutdown")
            return stats

        async def summary_pass() -> Any:
            # Let the owner report its tally and settle any transaction. Only
            # the generation child can be abandoned at the absolute deadline.
            return await writer.process_scope(
                limit=summary_limit,
                target_paths=normalized_paths,
                max_batches=1,
                cancel_check=cancel_check,
                deadline=deadline,
            )

        switched_off = summaries_off_reason(summarization_config)
        while remaining_missing > 0 and not switched_off:
            if expired():
                return stage_timeout()
            if cancel_check is not None and cancel_check():
                return cancelled()
            if not generation_current():
                return fenced()
            if (
                not ctx.staging
                and isinstance(active_store, SQLiteStore)
                and active_store.has_foreign_chunk_summary(normalized_paths)
            ):
                stats.update(
                    summary_scope_drained=False,
                    summary_missing_chunks=remaining_missing,
                    summary_remaining_chunks=remaining_missing,
                    semantic_stage="blocked_summary_ownership",
                    semantic_blocked=len(normalized_paths),
                    semantic_error="A selected chunk's summary belongs to another file",
                )
                emit_progress(
                    "blocked_summary_ownership", "semantic_closeout", "summary_call_shutdown"
                )
                return stats
            try:
                summary_result = _run_coro_blocking(summary_pass())
            except _SummaryLoopBusy:
                if not generation_current():
                    return fenced()
                stats.update(
                    summary_scope_drained=False,
                    summary_missing_chunks=remaining_missing,
                    summary_remaining_chunks=remaining_missing,
                    semantic_stage="blocked_summary_generation",
                    semantic_blocked=len(normalized_paths),
                    semantic_error="Summary workers are busy. Retry after active calls drain.",
                )
                emit_progress(
                    "blocked_summary_generation", "semantic_closeout", "summary_call_shutdown"
                )
                return stats
            except TimeoutError:
                if not generation_current():
                    return fenced()
                if expired():
                    return stage_timeout()
                refreshed_missing = self._count_missing_summaries_for_paths(ctx, normalized_paths)
                if refreshed_missing < remaining_missing:
                    remaining_missing = refreshed_missing
                    previous_missing = refreshed_missing
                    plateau_passes = 0
                if summary_limit > min_summary_limit:
                    summary_limit = max(min_summary_limit, summary_limit // 2)
                    continue
                return stage_timeout()
            pass_work = getattr(summary_result, "work", SummaryWork())
            work.add(pass_work)
            stats["summary_work"] = work.to_dict()
            stats["summaries_committed"] += getattr(summary_result, "summaries_committed", 0)
            stats["summaries_written"] += summary_result.summaries_written
            stats["summary_chunks_attempted"] += summary_result.chunks_attempted
            if getattr(summary_result, "write_fenced", False) or not generation_current():
                missing = getattr(summary_result, "remaining_chunks", remaining_missing)
                stats["summary_missing_chunks"] = stats["summary_remaining_chunks"] = missing
                return fenced()
            if getattr(summary_result, "blocked_call_reason", None) == "timeout":
                summary_missing_ids.extend(summary_result.missing_chunk_ids)
                remaining_missing = self._count_missing_summaries_for_paths(ctx, normalized_paths)
                stats["summary_missing_chunks"] = remaining_missing
                stats["summary_remaining_chunks"] = remaining_missing
                stats["summary_scope_drained"] = False
                stats["summary_call_timed_out"] = True
                stats["summary_call_file_path"] = getattr(
                    summary_result, "blocked_call_file_path", None
                )
                stats["summary_call_chunk_ids"] = list(
                    getattr(summary_result, "blocked_call_chunk_ids", []) or []
                )
                stats["summary_call_timeout_seconds"] = getattr(
                    summary_result, "blocked_call_timeout_seconds", None
                )
                stats["semantic_stage"] = "blocked_summary_call_timeout"
                stats["semantic_blocked"] = len(normalized_paths)
                timeout_seconds = getattr(summary_result, "blocked_call_timeout_seconds", None)
                timeout_detail = (
                    f" after {timeout_seconds:.3g} seconds"
                    if isinstance(timeout_seconds, (int, float))
                    else ""
                )
                timed_out_path = getattr(summary_result, "blocked_call_file_path", None)
                # The stage deadline also cuts a call short; name the limit that did.
                # It comes before the path because sync output truncates long errors.
                limit_message = (
                    stage_limit_message
                    if expired()
                    else summary_call_limit_hint(settings, profile_id)
                )
                stats["semantic_error"] = (
                    f"Authoritative summary call timed out{timeout_detail}: {limit_message}. "
                    f"{remaining_missing} chunks still require summaries, "
                    f"starting with {timed_out_path or 'unknown file'}"
                )
                if summary_missing_ids:
                    stats["summary_missing_chunk_ids"] = sorted(set(summary_missing_ids))
                emit_progress(
                    "blocked_summary_call_timeout",
                    "semantic_closeout",
                    "summary_call_shutdown",
                )
                return stats
            if expired():
                return stage_timeout()
            if getattr(summary_result, "cancelled", False):
                return cancelled()
            stats["summary_passes"] += 1
            summary_missing_ids.extend(summary_result.missing_chunk_ids)
            remaining_missing = self._count_missing_summaries_for_paths(ctx, normalized_paths)
            stats["summary_remaining_chunks"] = remaining_missing
            stats["summary_scope_drained"] = remaining_missing == 0
            if summary_result.summaries_written > 0 and remaining_missing > 0:
                if remaining_missing < previous_missing:
                    plateau_passes = 0
                else:
                    plateau_passes += 1
                    if plateau_passes >= 2:
                        stats["summary_missing_chunks"] = remaining_missing
                        stats["semantic_stage"] = "blocked_summary_plateau"
                        stats["semantic_blocked"] = len(normalized_paths)
                        stats["semantic_error"] = (
                            "Summary generation plateaued before strict semantic indexing could start"
                        )
                        if summary_missing_ids:
                            stats["summary_missing_chunk_ids"] = sorted(set(summary_missing_ids))
                        emit_progress(
                            "blocked_summary_plateau",
                            "semantic_closeout",
                            "semantic_closeout",
                        )
                        return stats
            # A bounded budget caps every completed pass while summaries remain.
            # A partial failure must not reselect the same targets in this run.
            if (
                remaining_missing > 0
                and max_summary_passes is not None
                and stats["summary_passes"] >= max_summary_passes
            ):
                stats["summary_missing_chunks"] = remaining_missing
                stats["summary_continuation_required"] = True
                stats["semantic_stage"] = "blocked_missing_summaries"
                stats["semantic_blocked"] = len(normalized_paths)
                stats["semantic_error"] = (
                    "Missing authoritative summaries blocked strict semantic indexing "
                    f"after {stats['summary_passes']} bounded summary passes; "
                    f"{remaining_missing} chunks still require summaries. "
                    "Set SEMANTIC_SUMMARY_PASS_BUDGET=0 to remove this limit, or run "
                    "`mcp-index repository summarize REPO`, and build again"
                )
                if summary_missing_ids:
                    stats["summary_missing_chunk_ids"] = sorted(set(summary_missing_ids))
                emit_progress(
                    "blocked_missing_summaries",
                    "semantic_closeout",
                    "semantic_closeout",
                )
                return stats
            if getattr(summary_result, "blocked_call_reason", None) or getattr(
                summary_result, "write_busy", False
            ):
                break
            if summary_result.summaries_written == 0:
                # Shrink an idle window without repeating provider calls.
                if (
                    remaining_missing >= previous_missing
                    and summary_limit > min_summary_limit
                    and not summary_result.missing_chunk_ids
                    and not pass_work.decision_attempts
                    and not pass_work.generation_calls
                ):
                    summary_limit = max(min_summary_limit, summary_limit // 2)
                    continue
                break
            previous_missing = remaining_missing

        stats["summary_missing_chunks"] = remaining_missing
        stats["summary_remaining_chunks"] = remaining_missing
        stats["summary_scope_drained"] = remaining_missing == 0
        if remaining_missing > 0:
            stats["semantic_stage"] = "blocked_missing_summaries"
            stats["semantic_blocked"] = len(normalized_paths)
            stats["semantic_error"] = (
                switched_off or "Missing authoritative summaries blocked strict semantic indexing"
            )
            if summary_missing_ids:
                stats["summary_missing_chunk_ids"] = sorted(set(summary_missing_ids))
            emit_progress(
                "blocked_missing_summaries",
                "semantic_closeout",
                "semantic_closeout",
            )
            return stats

        if not generation_current():
            return fenced()
        if cancel_check is not None and cancel_check():
            return cancelled()
        if expired():
            return stage_timeout()
        if ctx.staging:
            _sem._prepare_for_writes()
            semantic_preflight: Dict[str, Any] = {
                "can_write_semantic_vectors": True,
                "blocker": None,
                "effective_config": {
                    "selected_profile": _sem.semantic_profile.profile_id,
                    "collection_name": _sem.collection,
                    "normalized_collection_name": _sem.collection,
                    "vector_dimension": _sem.embedding_dimension,
                    "distance_metric": _sem.distance_metric,
                },
            }
        else:
            semantic_preflight = run_semantic_preflight(
                settings=settings,
                strict=False,
            ).to_dict()
        if not generation_current():
            return fenced()
        if cancel_check is not None and cancel_check():
            return cancelled()
        if expired():
            return stage_timeout()
        collection_bootstrap = summarize_collection_bootstrap(semantic_preflight)
        if not semantic_preflight.get("can_write_semantic_vectors", True):
            blocker = semantic_preflight.get("blocker") or {}
            if blocker.get("code") == "collection_missing":
                stats["semantic_collection_bootstrap"] = bootstrap_active_profile_collection(
                    settings=settings,
                    profile=profile_id,
                ).to_dict()
                if not generation_current():
                    return fenced()
                if cancel_check is not None and cancel_check():
                    return cancelled()
                if expired():
                    return stage_timeout()
                semantic_preflight = run_semantic_preflight(
                    settings=settings,
                    strict=False,
                ).to_dict()
            else:
                stats["semantic_collection_bootstrap"] = collection_bootstrap.to_dict()
        else:
            stats["semantic_collection_bootstrap"] = collection_bootstrap.to_dict()

        if not semantic_preflight.get("can_write_semantic_vectors", True):
            stats["semantic_stage"] = "blocked_preflight"
            stats["semantic_blocked"] = len(normalized_paths)
            stats["semantic_blocker"] = semantic_preflight.get("blocker")
            stats["semantic_error"] = (semantic_preflight.get("blocker") or {}).get("message")
            emit_progress(
                "blocked_preflight",
                "semantic_closeout",
                "semantic_closeout",
            )
            return stats
        if cancel_check is not None and cancel_check():
            return cancelled()

        if expired():
            return stage_timeout()

        def verify_stored_file(path: Path) -> Tuple[int, str, str]:
            if (
                admitted is None
                or not generation_current()
                or _sem.sqlite_store is not active_store
            ):
                raise RuntimeError("Semantic input generation is no longer current")
            repo_path = getattr(ctx.registry_entry, "path", None) or ctx.workspace_root
            repo = active_store.get_repository(str(Path(repo_path).expanduser().resolve()))
            row = active_store.get_file_by_path(path, repo["id"]) if repo else None
            if not row or not row["content_hash"]:
                raise RuntimeError("Strict semantic input has no current stored file")

            source = path.read_bytes()
            raw_hash = hashlib.sha256(source).hexdigest()
            if raw_hash != row["content_hash"]:
                # Dispatcher shards hash decoded text with universal newlines.
                try:
                    content = source.decode("utf-8")
                except UnicodeDecodeError:
                    content = source.decode("latin-1")
                content = content.replace("\r\n", "\n").replace("\r", "\n")
                if self._get_file_hash(content) != row["content_hash"]:
                    raise RuntimeError("Strict semantic input differs from the stored file")
            if not generation_current():
                raise RuntimeError("Semantic input generation is no longer current")
            return row["id"], row["content_hash"], raw_hash

        def index_batch() -> Dict[str, Any] | None:
            contract = (
                self.get_semantic_summary_contract(ctx)
                if callable(getattr(writer, "_prompt_fingerprint", None))
                else None
            )
            if (
                not generation_current()
                or (cancel_check is not None and cancel_check())
                or expired()
            ):
                return None
            return _sem.index_files_batch(
                normalized_paths,
                embed_batch_size=1000,
                require_summaries=True,
                semantic_preflight=semantic_preflight,
                expected_summary_contract=contract,
                verify_stored_file=None if ctx.staging else verify_stored_file,
            )

        try:
            sem_stats = _run_blocking_with_timeout(
                index_batch,
                timeout_seconds=max(0.0, deadline - time.monotonic()),
                timeout_message=(
                    f"{stage_limit_message}. Vector writes were still running; "
                    "this process exits if they do not stop within a few seconds"
                ),
            )
            if not generation_current():
                return fenced()
            if sem_stats is None:
                return stage_timeout() if expired() else cancelled()
        except TimeoutError:
            stats["semantic_stage"] = "blocked_semantic_batch_timeout"
            stats["semantic_blocked"] = len(normalized_paths)
            stats["semantic_error"] = (
                f"{stage_limit_message}. Vector writes timed out after summaries were generated"
            )
            emit_progress(
                "blocked_semantic_batch_timeout",
                "semantic_closeout",
                "semantic_closeout",
            )
            return stats
        stats["semantic_indexed"] = sem_stats.get("files_indexed", 0)
        stats["semantic_failed"] = sem_stats.get("files_failed", 0)
        stats["semantic_skipped"] = sem_stats.get("files_skipped", 0)
        stats["semantic_blocked"] = sem_stats.get("files_blocked", 0)
        stats["total_embedding_units"] = sem_stats.get("total_embedding_units", 0)
        if sem_stats.get("semantic_blocker") is not None:
            stats["semantic_blocker"] = sem_stats.get("semantic_blocker")
        if sem_stats.get("semantic_error"):
            stats["semantic_error"] = sem_stats.get("semantic_error")
        if stats["semantic_blocked"] > 0:
            stats["semantic_stage"] = "blocked_semantic_batch"
            if "semantic_error" not in stats:
                stats["semantic_error"] = (
                    "Semantic batch writes were blocked after summaries were generated"
                )
        elif stats["semantic_failed"] > 0:
            stats["semantic_stage"] = "failed_semantic_batch"
        elif stats["semantic_indexed"] > 0:
            stats["semantic_stage"] = "indexed"
        else:
            stats["semantic_stage"] = "skipped"
        emit_progress(stats["semantic_stage"], "semantic_closeout", "semantic_closeout")
        return stats

    def _count_missing_summaries_for_paths(self, ctx: RepoContext, paths: List[Path]) -> int:
        active_store = getattr(ctx, "sqlite_store", None)
        if active_store is None or not paths:
            return 0

        normalized_paths = sorted(Path(path).resolve(strict=False).as_posix() for path in paths)
        placeholders = ", ".join("?" for _ in normalized_paths)
        contract = self.get_semantic_summary_contract(ctx) or {}
        profile_id = contract.get("profile_id")
        prompt_fingerprint = contract.get("prompt_fingerprint")
        with sqlite3.connect(active_store.db_path) as conn:
            # CHUNKERSAFE Lane A: fail closed before a scheme-dependent code_chunks
            # read over an incompatible/rebuilding index.
            assert_chunk_scheme_readable(conn)
            row = conn.execute(
                f"""SELECT COUNT(*)
                    FROM code_chunks c
                    JOIN files f ON c.file_id = f.id
                    LEFT JOIN chunk_summaries cs ON c.chunk_id = cs.chunk_hash
                    WHERE (? IS NULL OR ? IS NULL OR cs.chunk_hash IS NULL
                           OR cs.is_authoritative IS NOT 1
                           OR cs.profile_id IS NOT ? OR cs.prompt_fingerprint IS NOT ?)
                      AND {SOURCE_CHUNKS}
                      AND f.path IN ({placeholders})""",
                (profile_id, prompt_fingerprint, profile_id, prompt_fingerprint, *normalized_paths),
            ).fetchone()
        return int(row[0]) if row else 0

    def _persist_index_shard(
        self,
        ctx: RepoContext,
        path: Path,
        content: str,
        language: str,
        shard: Dict[str, Any],
    ) -> None:
        """Persist a plugin-returned shard into the host SQLite store.

        Sandboxed plugins cannot receive SQLite capabilities, so the dispatcher
        owns durable writes from their returned shard.
        """
        sqlite_store = ctx.sqlite_store
        if not isinstance(sqlite_store, SQLiteStore):
            return

        repo_path = Path(
            getattr(ctx.registry_entry, "path", ctx.workspace_root) or ctx.workspace_root
        )
        repo_name = getattr(ctx.registry_entry, "name", None) or repo_path.name
        try:
            relative_path = str(path.relative_to(Path(ctx.workspace_root))).replace("\\", "/")
        except ValueError:
            relative_path = sqlite_store.path_resolver.normalize_path(path)
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if language == "c" and isinstance(shard, dict) and shard.get("language") == "cpp":
            language = "cpp"  # The C plugin owns ``.h`` and found C++ in this one (#231).
        metadata = shard.get("metadata") if isinstance(shard, dict) else None
        failures = {
            key: shard[key]
            for key in (PARSE_FAILURE_KEY, CHUNK_FAILURE_KEY)
            if isinstance(shard, dict) and shard.get(key)
        }
        shard_chunks = shard.get("chunks") if isinstance(shard, dict) else None
        if shard_chunks is None:
            try:
                from chunker import chunk_text

                shard_chunks = [chunk.__dict__ for chunk in chunk_text(content, language)]
            except Exception as exc:
                logger.debug("Host chunk derivation failed for %s: %s", path, type(exc).__name__)
                if reason := chunking_failure_reason(exc):
                    failures[CHUNK_FAILURE_KEY] = reason
                shard_chunks = []
        if language in DECLARED_NAMES_LANGUAGES and MISSING_GRAMMAR_KEY not in (metadata or {}):
            metadata = {**(metadata or {}), DECLARED_NAMES_KEY: True}
            if language == "kotlin":
                metadata[WHOLE_NAMES_KEY] = True
        if failures:
            # The row is the record: replacing, moving or removing the file updates it.
            metadata = {**(metadata or {}), **failures}
        with sqlite_store._get_connection() as conn:
            # Take the writer lock before reading the old owner. A failed shard
            # must roll back its file metadata along with the derived rows.
            repository_row = sqlite_store.ensure_repository_row(repo_path, name=repo_name)
            previous = conn.execute(
                "SELECT path, content_hash, hash, is_deleted FROM files "
                "WHERE repository_id=? AND relative_path=?",
                (repository_row, relative_path),
            ).fetchone()
            file_id = sqlite_store.store_file(
                repository_id=repository_row,
                path=path,
                relative_path=relative_path,
                language=language,
                size=len(content.encode("utf-8")),
                hash=content_hash,
                content_hash=content_hash,
                metadata=metadata,
            )
            # Central chunk-scheme guard (CHUNKERSAFE Lane A): the dispatcher raw
            # upsert bypasses SQLiteStore.store_chunk, so route it through the same
            # check before any delete/insert. Stamps an empty index; raises
            # ChunkSchemeMismatchError (refusing the write) on a scheme mismatch.
            sqlite_store._assert_chunk_scheme_writable(conn, chunk_type="code")
            self._clear_file_index_rows(
                sqlite_store,
                file_id,
                conn=conn,
                preserve_summaries=bool(
                    previous
                    and not previous["is_deleted"]
                    and (previous["content_hash"] or previous["hash"]) == content_hash
                ),
                previous_path=previous["path"] if previous else None,
            )

            # Only exact, unique file-local spans establish a symbol link.
            symbols_by_span: Dict[Tuple[int, int], Optional[int]] = {}
            for symbol in shard.get("symbols", []) if isinstance(shard, dict) else []:
                if not isinstance(symbol, dict):
                    continue
                name = symbol.get("symbol") or symbol.get("name")
                if not name:
                    continue
                span = symbol.get("span") or ()
                line_start = symbol.get("line_start") or symbol.get("line")
                line_end = symbol.get("line_end")
                if not line_start and isinstance(span, (list, tuple)) and span:
                    line_start = span[0]
                if not line_end and isinstance(span, (list, tuple)) and len(span) > 1:
                    line_end = span[1]
                line_start = int(line_start or 1)
                line_end = int(line_end or line_start)
                cursor = conn.execute(
                    """INSERT INTO symbols
                       (file_id, name, kind, line_start, line_end, column_start,
                        column_end, signature, documentation, metadata, token_count, token_model)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        file_id,
                        str(name),
                        str(symbol.get("kind") or "symbol"),
                        line_start,
                        line_end,
                        symbol.get("column_start") or symbol.get("column"),
                        symbol.get("column_end"),
                        symbol.get("signature"),
                        symbol.get("documentation") or symbol.get("doc"),
                        json.dumps(symbol.get("metadata") or symbol),
                        None,
                        None,
                    ),
                )
                key = (line_start, line_end)
                symbols_by_span[key] = cursor.lastrowid if key not in symbols_by_span else None
                sqlite_store._store_trigrams(conn, cursor.lastrowid, str(name))

            if ctx.staging:
                from chunker.types import compute_definition_id, compute_file_id, compute_node_id

                shard_chunks = [dict(chunk) for chunk in shard_chunks if isinstance(chunk, dict)]
                identities = {}
                for chunk in shard_chunks:
                    route = (
                        chunk.get("qualified_route")
                        or chunk.get("parent_route")
                        or [
                            f"{chunk.get('node_type') or 'chunk'}@L{chunk.get('start_line') or chunk.get('line_start') or 1}"
                        ]
                    )
                    node_id = compute_node_id(
                        relative_path,
                        language,
                        route,
                        int(chunk.get("byte_start") or chunk.get("content_start") or 0),
                        str(chunk.get("content") or ""),
                    )
                    identities[chunk.get("node_id") or chunk.get("chunk_id")] = node_id
                    chunk.update(
                        chunk_id=node_id,
                        node_id=node_id,
                        file_id=compute_file_id(relative_path),
                        definition_id=compute_definition_id(relative_path, language, route),
                    )
                for chunk in shard_chunks:
                    if chunk.get("parent_chunk_id"):
                        chunk["parent_chunk_id"] = identities.get(chunk["parent_chunk_id"])

            for index, chunk in enumerate(shard_chunks):
                if not isinstance(chunk, dict):
                    continue
                chunk_content = str(chunk.get("content") or "")
                if not chunk_content:
                    continue
                start = int(chunk.get("content_start") or chunk.get("byte_start") or 0)
                end = int(
                    chunk.get("content_end") or chunk.get("byte_end") or start + len(chunk_content)
                )
                line_start = int(chunk.get("line_start") or chunk.get("start_line") or 1)
                line_end = int(chunk.get("line_end") or chunk.get("end_line") or line_start)
                chunk_id = str(
                    chunk.get("chunk_id")
                    or hashlib.sha256(
                        f"{relative_path}:{index}:{start}:{end}".encode("utf-8")
                    ).hexdigest()
                )
                conn.execute(
                    """INSERT INTO code_chunks
                       (file_id, symbol_id, content, content_start, content_end,
                        line_start, line_end, chunk_id, node_id, treesitter_file_id,
                        symbol_hash, definition_id, token_count, token_model,
                        chunk_type, language, node_type, parent_chunk_id, depth,
                        chunk_index, metadata)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(file_id, chunk_id) DO UPDATE SET
                       symbol_id=excluded.symbol_id,
                       content=excluded.content,
                       content_start=excluded.content_start,
                       content_end=excluded.content_end,
                       line_start=excluded.line_start,
                       line_end=excluded.line_end,
                       node_id=excluded.node_id,
                       treesitter_file_id=excluded.treesitter_file_id,
                       symbol_hash=excluded.symbol_hash,
                       definition_id=excluded.definition_id,
                       token_count=excluded.token_count,
                       token_model=excluded.token_model,
                       chunk_type=excluded.chunk_type,
                       language=excluded.language,
                       node_type=excluded.node_type,
                       parent_chunk_id=excluded.parent_chunk_id,
                       depth=excluded.depth,
                       chunk_index=excluded.chunk_index,
                       metadata=excluded.metadata,
                       updated_at=CURRENT_TIMESTAMP""",
                    (
                        file_id,
                        symbols_by_span.get((line_start, line_end)),
                        chunk_content,
                        start,
                        end,
                        line_start,
                        line_end,
                        chunk_id,
                        str(chunk.get("node_id") or chunk_id),
                        str(chunk.get("file_id") or relative_path),
                        chunk.get("symbol_hash"),
                        chunk.get("definition_id"),
                        chunk.get("token_count"),
                        chunk.get("token_model"),
                        chunk.get("chunk_type") or "code",
                        language,
                        chunk.get("node_type"),
                        chunk.get("parent_chunk_id"),
                        int(chunk.get("depth") or 0),
                        int(chunk.get("chunk_index") or index),
                        json.dumps(
                            _merge_chunk_source_metadata(
                                chunk.get("metadata"),
                                chunk_content,
                                line_start,
                            )
                        ),
                    ),
                )

            conn.execute(
                "INSERT INTO fts_code (content, file_id) VALUES (?, ?)", (content, file_id)
            )

    def _clear_file_index_rows(
        self,
        sqlite_store: SQLiteStore,
        file_id: int,
        conn: Optional[sqlite3.Connection] = None,
        preserve_summaries: bool = False,
        previous_path: Optional[str] = None,
    ) -> None:
        if conn is None:
            with sqlite_store._get_connection() as owned_conn:
                self._clear_file_index_rows(
                    sqlite_store,
                    file_id,
                    conn=owned_conn,
                    preserve_summaries=preserve_summaries,
                    previous_path=previous_path,
                )
                return
        sqlite_store.delete_chunks_for_file(
            file_id, preserve_imported=True, preserve_summaries=preserve_summaries
        )
        # Clear dependent rows before deleting symbols, even if no document
        # survives. Legacy BM25 tables and embeddings may still own references.
        retained = conn.execute(
            "SELECT 1 FROM code_chunks WHERE file_id=? LIMIT 1", (file_id,)
        ).fetchone()
        sqlite_store.clear_shared_source_rows(
            conn,
            file_id,
            clear_metadata=False,
            previous_path=previous_path,
            refresh_fts=bool(retained),
        )
        if not retained:
            sqlite_store.clear_fts_code_rows(conn, file_id, previous_path=previous_path)

    def get_statistics(self, ctx: RepoContext) -> Dict[str, Any]:
        """Get statistics about indexed files and languages."""
        try:
            if isinstance(ctx.sqlite_store, SQLiteStore):
                counts = ctx.sqlite_store.indexed_file_counts()
                return {"total": sum(counts.values()), "by_language": counts}

            # Legacy plugins can operate without a persisted generation.
            by_language: Dict[str, int] = {}
            with self._file_cache_lock:
                cached_paths = list(self._file_cache.keys())
            for file_path in cached_paths:
                for lang, plugin in self._lang_cache.items():
                    if plugin.supports(Path(file_path)):
                        by_language[lang] = by_language.get(lang, 0) + 1
                        break
            return {
                "total": len(cached_paths),
                "by_language": by_language,
            }
        except Exception as exc:
            record_handled_error(__name__, exc)
            return {"total": 0, "by_language": {}}

    @_semantic_operation
    def _drain_pending_vector_deletions(self, ctx: RepoContext) -> None:
        """Best-effort recovery drain of the remote-vector crash-ledger (I4).

        A crashed chunk-scheme rebuild durably records orphaned remote (Qdrant)
        point ids in the SQLite ``pending_vector_deletions`` ledger, but the local
        ``semantic_points`` mappings are already gone, so nothing else will ever
        clean the remote vectors. Reindex is the natural recovery point: here BOTH
        the store and a semantic (Qdrant) client are available, so finish the
        deferred remote delete and clear only the rows actually drained.

        No-ops cleanly when semantic indexing is disabled (no client) or the store
        predates the ledger, and never raises - a recovery failure must not crash
        the reindex it is hooked into.
        """
        store = getattr(ctx, "sqlite_store", None)
        if ctx.staging:
            return
        if store is None or not hasattr(store, "drain_pending_vector_deletions"):
            return
        try:
            sem = self._get_semantic_indexer(ctx)
        except Exception:  # semantic client build is best-effort here
            sem = None
        if sem is None or not hasattr(sem, "delete_remote_points"):
            return
        try:
            result = store.drain_pending_vector_deletions(
                lambda collection, point_ids: sem.delete_remote_points(
                    point_ids, collection=collection
                ),
                only_collection=_deletion_collection(ctx, sem),
            )
        except Exception as exc:  # store method is fail-safe, but never crash reindex
            logger.warning("Pending-vector-deletion drain skipped: %s", type(exc).__name__)
            return
        if result.get("rows_drained") or result.get("groups_failed"):
            logger.info(
                "Pending-vector-deletion drain: %s drained, %s remaining, " "%s group(s) deferred",
                result.get("rows_drained"),
                result.get("rows_remaining"),
                result.get("groups_failed"),
            )

    def _require_pending_vector_deletions_drained(
        self, ctx: RepoContext, sem: Optional[SemanticIndexer], *, admitted: str | None = None
    ) -> None:
        """Fence a direct mutation until its orphaned remote vectors are deleted."""
        store = ctx.sqlite_store
        if ctx.staging or not isinstance(store, SQLiteStore):
            return
        if not store.has_pending_vector_deletions():
            return
        if sem is None:
            raise RuntimeError("Required semantic deletion did not complete")
        if admitted is None:
            admitted = _incremental_generation(ctx)

        def check_generation() -> None:
            if admitted is not None:
                if self._semantic_registry is not None:
                    self._semantic_registry._resolve(ctx.repo_id, ctx)
                if generation(ctx) != admitted or (
                    store.registry_binding is not None
                    and store.registry_binding != StoreRegistry.binding(ctx.registry_entry)
                ):
                    raise RuntimeError("Index generation changed during vector cleanup")

        def delete(collection: str | None, point_ids: list[Any]) -> None:
            check_generation()
            sem.delete_remote_points(point_ids, collection=collection)
            check_generation()

        owner = _deletion_collection(ctx, sem)
        check_generation()
        outcome = store.drain_pending_vector_deletions(delete, only_collection=owner)
        check_generation()
        if outcome["groups_failed"] or store.has_pending_vector_deletions(owner):
            raise RuntimeError("Required semantic deletion did not complete")

    def _finish_vector_deletions(
        self,
        ctx: RepoContext,
        path: Path,
        sem: Optional[SemanticIndexer],
        stats: Optional[Dict[str, Any]],
    ) -> Optional[IndexResult]:
        """Keep completed semantic work visible when only the strict drain fails."""
        try:
            self._require_pending_vector_deletions_drained(ctx, sem)
        except Exception as exc:
            return IndexResult(
                IndexResultStatus.ERROR,
                path,
                None,
                None,
                str(exc),
                semantic={**(stats or {}), "pending_vector_deletion": True},
            )
        # A missing lease can leave no orphan rows (e.g. a rename). The file
        # still needs its first semantic batch when the registry recovers.
        if (
            sem is None
            and _incremental_generation(ctx) is not None
            and self._semantic_enabled
            and (self._semantic_registry is not None or self._is_registered_context(ctx))
        ):
            return IndexResult(
                IndexResultStatus.ERROR,
                path,
                None,
                None,
                "Semantic indexer unavailable",
                semantic={"semantic_blocked": 1},
            )
        return None

    @_semantic_operation
    def retry_pending_vector_deletions(self, ctx: RepoContext, admitted: str) -> None:
        """Retry a direct mutation's ledger under a fresh semantic lease."""
        if ctx.staging:
            return
        sem = self._get_semantic_indexer(ctx)
        self._require_pending_vector_deletions_drained(ctx, sem, admitted=admitted)

    @_semantic_operation
    def index_directory(
        self,
        ctx: RepoContext,
        directory: Path,
        recursive: bool = True,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        grammar_availability: Any = None,
    ) -> Dict[str, Any]:
        """Index all files in a directory, respecting ignore patterns.

        ``grammar_availability`` (a ``grammar_cache.GrammarAvailability``) opts
        in to per-language degradation (Consiliency/Code-Index-MCP#117): files
        of a language it lists are skipped before any plugin runs, and a file
        that still fails with ``grammar_unavailable`` is deferred instead of
        failed. Both are reported in ``deferred_files`` and
        ``degraded_languages``; the caller must drop every stored row of those
        languages. ``None`` (the default) keeps the fail-closed behaviour. A
        complete snapshot skips nothing up front but still defers a file whose
        grammar is lost mid-build; ``deferred_files``/``degraded_languages``
        then appear only once a file is deferred.
        """
        directory = self._input_path(ctx, directory)
        logger.info(f"Indexing directory: {directory} (recursive={recursive})")

        # Recovery point (I4): finish any deferred remote-vector deletions left by
        # a crashed chunk-scheme rebuild before we repopulate. Reindex is where both
        # the store and a semantic (Qdrant) client are available; best-effort so a
        # recovery failure can never block the reindex.
        self._drain_pending_vector_deletions(ctx)

        stats: Dict[str, Any] = {
            "total_files": 0,
            "indexed_files": 0,
            "ignored_files": 0,
            "failed_files": 0,
            "by_language": {},
            "summaries_written": 0,
            "summary_chunks_attempted": 0,
            "summary_missing_chunks": 0,
            "semantic_indexed": 0,
            "semantic_failed": 0,
            "semantic_skipped": 0,
            "semantic_blocked": 0,
            "semantic_stage": "not_run",
            "lexical_stage": "not_run",
            "lexical_files_attempted": 0,
            "lexical_files_completed": 0,
            "last_progress_path": None,
            "in_flight_path": None,
            "low_level_blocker": None,
            "storage_diagnostics": None,
        }
        if grammar_availability is not None and not grammar_availability.complete:
            stats["deferred_files"] = 0
            stats["degraded_languages"] = {}

        def defer(language: Optional[str], grammars) -> None:
            # Added on first use when the snapshot was complete, so a walk
            # that defers nothing returns the same stats as before #117.
            stats["deferred_files"] = stats.get("deferred_files", 0) + 1
            entry = stats.setdefault("degraded_languages", {}).setdefault(
                language or "unknown", {"grammars": [], "files": 0}
            )
            entry["files"] += 1
            entry["grammars"] = sorted(set(entry["grammars"]) | set(grammars or ()))

        def emit_progress(stage: str, stage_family: str, blocker_source: str) -> None:
            if progress_callback is None:
                return
            progress_callback(
                {
                    "stage": stage,
                    "stage_family": stage_family,
                    "blocker_source": blocker_source,
                    "lexical_stage": stats.get("lexical_stage"),
                    "semantic_stage": stats.get("semantic_stage"),
                    "last_progress_path": stats.get("last_progress_path"),
                    "in_flight_path": stats.get("in_flight_path"),
                    "summary_call_timed_out": stats.get("summary_call_timed_out", False),
                    "summary_call_file_path": stats.get("summary_call_file_path"),
                    "summary_call_chunk_ids": list(stats.get("summary_call_chunk_ids", []) or []),
                    "summary_call_timeout_seconds": stats.get("summary_call_timeout_seconds"),
                }
            )

        policy_root = (
            ctx.workspace_root if directory.is_relative_to(ctx.workspace_root) else directory
        )
        is_excluded = build_walker_filter(policy_root)

        # Walk directory while pruning excluded directories early.
        if recursive:

            def walk_error(error: OSError) -> None:
                # A partial traversal cannot certify that a staged refresh succeeded.
                raise error

            def iter_files() -> Iterable[Path]:
                # followlinks=False (default, made explicit) keeps us cycle-safe.
                for current_root, dirnames, filenames in os.walk(
                    directory, followlinks=False, onerror=walk_error
                ):
                    root_path = Path(current_root)
                    dirnames[:] = [
                        dirname
                        for dirname in dirnames
                        if dirname not in _INDEX_EXCLUDED_DIRS
                        and not is_excluded(root_path / dirname)
                    ]
                    for filename in filenames:
                        yield root_path / filename

        else:

            def iter_files() -> Iterable[Path]:
                for path in directory.glob("*"):
                    if path.is_file():
                        yield path

        # Collect paths that were successfully indexed for batch semantic embedding
        semantically_indexed_paths: List[Path] = []

        for path in iter_files():
            if cancel_check is not None and cancel_check():
                stats["lexical_stage"] = "cancelled"
                stats["in_flight_path"] = None
                stats["cancelled"] = True
                emit_progress("cancelled", "lexical", "lexical_mutation")
                break
            if not path.is_file():
                continue

            stats["total_files"] += 1

            admission = self.index_admission_reason(ctx.repo_id, path, policy_root, is_excluded)
            if admission == "unreadable":
                continue
            if admission:
                if admission == "oversized":
                    logger.warning("skipping oversized file: %s", path)
                stats["ignored_files"] += 1
                continue

            if grammar_availability is not None:
                file_language = get_language_by_extension(path.suffix.lower())
                if grammar_availability.defers(file_language):
                    # Decided once for the whole build: never half a language.
                    defer(file_language, grammar_availability.missing(file_language))
                    continue

            try:
                mutation = self._index_file_with_lexical_timeout(
                    ctx,
                    path,
                    stats,
                    progress_callback=emit_progress,
                )
                if grammar_availability is not None and is_grammar_unavailable_result(mutation):
                    # The grammar disappeared after the build started.
                    from mcp_server.utils import grammar_cache

                    language = mutation.language or get_language_by_extension(path.suffix.lower())
                    defer(
                        language,
                        grammar_cache.unavailable_languages([language] if language else []).get(
                            language, ()
                        ),
                    )
                    continue
                if mutation.status == IndexResultStatus.INDEXED:
                    stats["indexed_files"] += 1
                    semantically_indexed_paths.append(path.resolve())
                    emit_progress("lexical_walking", "lexical", "lexical_mutation")
                elif self._is_non_indexable_result(mutation):
                    # Unchanged files, or files admission rejected at index time.
                    # An admitted file whose plugin did not resolve is a failure
                    # below, so the previous generation is kept (#111 review).
                    stats["ignored_files"] += 1
                else:
                    stats["failed_files"] += 1
                    if mutation.error:
                        stats.setdefault("errors", []).append(f"{path}: {mutation.error}")
                    if self._is_storage_lock_error(mutation.error):
                        self._record_low_level_blocker(
                            ctx,
                            stats,
                            code="sqlite_runtime_failure",
                            message=mutation.error,
                            path=path,
                            stage="blocked_storage_error",
                        )
                        break

                # Track by language
                language = get_language_by_extension(path.suffix)
                if language:
                    stats["by_language"][language] = stats["by_language"].get(language, 0) + 1

            except TimeoutError as exc:
                logger.error("Lexical indexing timed out for %s: %s", path, type(exc).__name__)
                stats["failed_files"] += 1
                self._record_low_level_blocker(
                    ctx,
                    stats,
                    code="lexical_file_timeout",
                    message=(f"Lexical indexing timed out while processing {path.name}"),
                    path=path,
                    stage="blocked_file_timeout",
                )
                emit_progress("blocked_file_timeout", "lexical", "lexical_mutation")
                break
            except sqlite3.OperationalError as exc:
                logger.error(
                    "SQLite operational error while indexing %s: %s", path, type(exc).__name__
                )
                stats["failed_files"] += 1
                self._record_low_level_blocker(
                    ctx,
                    stats,
                    code="sqlite_runtime_failure",
                    message=str(exc),
                    path=path,
                    stage="blocked_storage_error",
                )
                emit_progress("blocked_storage_error", "lexical", "lexical_mutation")
                break
            except Exception as e:
                logger.error(f"Failed to index {path}: {type(e).__name__}")
                stats["failed_files"] += 1
                stats.setdefault("errors", []).append(f"{path}: {type(e).__name__}")

            if stats["low_level_blocker"] is not None:
                break

        if stats["low_level_blocker"] is None:
            if stats.get("cancelled"):
                stats["lexical_stage"] = "cancelled"
                stats["in_flight_path"] = None
            else:
                stats["lexical_stage"] = "completed"
                stats["in_flight_path"] = None
                emit_progress(
                    "force_full_closeout_handoff",
                    "final_closeout",
                    "final_closeout",
                )

        if ctx.staging is True and isinstance(ctx.sqlite_store, SQLiteStore):
            # The build checks this again. Checked here so that no paid work starts
            # for an index that will not be published (#208).
            refusal = ctx.sqlite_store.parse_failure_refusal(first_build=ctx.first_build)
            if refusal:
                stats["failed_files"] += 1
                stats.setdefault("errors", []).append(refusal)

        # Batch semantic embedding — O(n/1000) API calls instead of O(n)
        _sem = self._get_semantic_indexer(ctx)
        stats["semantic_paths_queued"] = len(semantically_indexed_paths)
        stats["semantic_indexer_present"] = _sem is not None
        if (
            stats["low_level_blocker"] is None
            and not stats.get("cancelled")
            and _sem
            and semantically_indexed_paths
            # A stage with a failed file is never published, nor would its vectors be.
            and not (ctx.staging is True and stats["failed_files"])
        ):
            try:
                stats.update(
                    self.rebuild_semantic_for_paths(
                        ctx,
                        semantically_indexed_paths,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                    )
                )
            except Exception as e:
                logger.error(f"Batch semantic indexing failed: {loggable_failure(e)}")
                storage_failure = self._classify_storage_closeout_failure(ctx, e)
                if storage_failure is not None:
                    stats["semantic_stage"] = "blocked_storage_error"
                    stats["semantic_blocked"] = len(semantically_indexed_paths)
                    stats["semantic_error"] = storage_failure["storage_failure_message"]
                    stats["semantic_blocker"] = {
                        "code": "storage_closeout",
                        "message": storage_failure["storage_failure_message"],
                    }
                    stats.update(storage_failure)
                    stats["storage_diagnostics"] = self._collect_storage_diagnostics(ctx)
                    emit_progress(
                        "blocked_storage_error",
                        "final_closeout",
                        "storage_closeout",
                    )
                else:
                    stats["semantic_stage"] = "failed"
                    stats["semantic_error"] = mismatch_advice(e) or redact_secrets(str(e))

        logger.info(
            f"Directory indexing complete: {stats['indexed_files']} indexed, "
            f"{stats['ignored_files']} ignored, {stats['failed_files']} failed"
            + (
                f", {stats['deferred_files']} deferred (grammar unavailable: "
                f"{', '.join(sorted(stats['degraded_languages']))})"
                if stats.get("deferred_files")
                else ""
            )
        )

        return stats

    def _index_file_with_lexical_timeout(
        self,
        ctx: RepoContext,
        path: Path,
        stats: Dict[str, Any],
        progress_callback: Optional[Callable[[str, str, str], None]] = None,
    ) -> IndexResult:
        stats["lexical_stage"] = "walking"
        stats["lexical_files_attempted"] += 1
        stats["in_flight_path"] = str(path.resolve())
        if progress_callback is not None:
            progress_callback("lexical_walking", "lexical", "lexical_mutation")
        mutation = _run_blocking_with_timeout(
            lambda: self.index_file(ctx, path, do_semantic=False),
            timeout_seconds=_get_lexical_timeout_seconds(),
        )
        stats["lexical_files_completed"] += 1
        stats["last_progress_path"] = str(path.resolve())
        stats["in_flight_path"] = None
        return mutation

    def _record_low_level_blocker(
        self,
        ctx: RepoContext,
        stats: Dict[str, Any],
        *,
        code: str,
        message: str,
        path: Path,
        stage: str,
    ) -> None:
        stats["lexical_stage"] = stage
        stats["in_flight_path"] = str(path.resolve())
        stats["low_level_blocker"] = {
            "code": code,
            "message": message,
            "path": str(path.resolve()),
        }
        stats["storage_diagnostics"] = self._collect_storage_diagnostics(ctx)

    def _collect_storage_diagnostics(self, ctx: RepoContext) -> Optional[Dict[str, Any]]:
        sqlite_store = getattr(ctx, "sqlite_store", None)
        if sqlite_store is None or not hasattr(sqlite_store, "health_check"):
            return None
        try:
            diagnostics: Dict[str, Any] = sqlite_store.health_check()
            return diagnostics
        except Exception as exc:
            return {
                "status": "unhealthy",
                "error": f"Storage diagnostics failed: {exc}",
            }

    def _classify_storage_closeout_failure(
        self, ctx: RepoContext, error: BaseException
    ) -> Optional[Dict[str, Any]]:
        sqlite_store = getattr(ctx, "sqlite_store", None)
        if sqlite_store is not None and hasattr(sqlite_store, "get_readonly_diagnostics"):
            diagnostics: Optional[Dict[str, Any]] = sqlite_store.get_readonly_diagnostics()
            if diagnostics is not None:
                return diagnostics
        if isinstance(error, TransientArtifactError):
            return classify_sqlite_storage_failure(error)
        if isinstance(error, sqlite3.OperationalError):
            return classify_sqlite_storage_failure(error)
        return None

    def _is_storage_lock_error(self, error: Optional[str]) -> bool:
        if not error:
            return False
        lowered = error.lower()
        return "database is locked" in lowered or "database table is locked" in lowered

    @staticmethod
    def _grammar_unavailable_error(language: Optional[str]) -> Optional[str]:
        """Return a ``grammar_unavailable`` error when ``language`` cannot parse.

        Checked after the plugin ran (an unsandboxed plugin with network access
        may have fetched the grammar on first use), and before the shard is
        persisted. A plugin that swallowed the missing grammar would otherwise
        store the file without chunks and the reindex would publish as ready
        (#116 review S3).
        """
        from mcp_server.utils import grammar_cache

        grammar = grammar_cache.unavailable_grammar(language)
        if grammar is None:
            return None
        message = str(grammar_cache.GrammarUnavailableError(str(language), grammar))
        logger.error("%s", message)
        return message

    def _is_non_indexable_result(self, mutation: IndexResult) -> bool:
        if mutation.status in {
            IndexResultStatus.SKIPPED_UNCHANGED,
            IndexResultStatus.SKIPPED_TOCTOU,
        }:
            return True
        return is_unsupported_file_result(mutation)

    def _admission_plugin_supports(self, repo_id: Optional[str]) -> Callable[[Path], bool]:
        """Return the plugin ``supports()`` check used by admission.

        Admission must not depend on which workers happen to be loaded, or the
        sweep and the build could disagree after workers are released. It
        consults only the plugins fixed when the dispatcher was built (injected
        or loaded at startup), then the compatibility plugin
        :meth:`_ensure_plugin_loaded` provides for the file's own language (an
        unavailable language is remembered after its first attempt). Plugins
        loaded later for the repository do not widen admission, and
        :meth:`index_file` rejects anything admission rejects, so the stored
        set stays deterministic. ``repo_id`` is accepted for interface symmetry.
        """

        def supports(path: Path) -> bool:
            plugins = list(getattr(self, "_admission_plugins", ()))
            for plugin in plugins:
                try:
                    if plugin.supports(path):
                        return True
                except Exception as exc:
                    logger.debug("Plugin supports() failed for %s: %s", path, type(exc).__name__)
            language = get_language_by_extension(path.suffix)
            return bool(language) and self._ensure_plugin_loaded(language) is not None

        return supports

    def index_admission_reason(
        self,
        repo_id: Optional[str],
        path: Path,
        root: Path,
        is_excluded: Callable[[Path], bool],
        size_bytes: Optional[int] = None,
    ) -> Optional[str]:
        """Return why the indexer would not store ``path``, or ``None``.

        This is the single admission predicate shared by :meth:`index_directory`,
        :meth:`index_file` and the watcher sweep.
        """
        return _index_admission_reason(
            path,
            root,
            is_excluded,
            size_bytes,
            plugin_supports=self._admission_plugin_supports(repo_id),
        )

    def search_documentation(
        self,
        ctx: RepoContext,
        topic: str,
        doc_types: Optional[List[str]] = None,
        limit: int = 20,
    ) -> Iterable[SearchResult]:
        """Search specifically across documentation files scoped to ctx.repo_id.

        Args:
            ctx: Repository context for storage routing
            topic: Topic to search for (e.g., "installation", "configuration")
            doc_types: Optional list of document types to search (e.g., ["readme", "guide", "api"])
            limit: Maximum number of results

        Returns:
            Search results from documentation files
        """
        # Default document types if not specified
        if doc_types is None:
            doc_types = [
                "readme",
                "documentation",
                "guide",
                "tutorial",
                "api",
                "changelog",
                "contributing",
            ]

        # Build search queries for different document types
        queries = []
        for doc_type in doc_types:
            queries.extend([f"{doc_type} {topic}", f"{topic} {doc_type}", f"{topic} in {doc_type}"])

        # Also search for the topic in common doc filenames
        queries.extend(
            [
                f"README {topic}",
                f"CONTRIBUTING {topic}",
                f"docs {topic}",
                f"documentation {topic}",
            ]
        )

        # Deduplicate queries
        queries = list(dict.fromkeys(queries))

        logger.info(
            "Cross-document search (topic_chars=%d, variations=%d)",
            len(topic or ""),
            len(queries),
        )

        # Use the enhanced search with document-specific handling
        all_results = []
        seen = set()

        for query in queries[:10]:
            for result in self.search(ctx, query, semantic=True, limit=limit):
                # Only include documentation files
                if self._is_documentation_file(result.get("file", "")):
                    key = f"{result['file']}:{result['line']}"
                    if key not in seen:
                        seen.add(key)
                        all_results.append(result)

        # Sort by relevance (score) and return top results
        all_results.sort(key=lambda r: r.get("score", 0.5) or 0.5, reverse=True)

        count = 0
        for result in all_results:
            if count >= limit:
                break
            yield result
            count += 1

    def health_check(self, ctx: RepoContext) -> Dict[str, Any]:
        """Perform a health check on all components."""
        health = {
            "status": "healthy",
            "components": {
                "dispatcher": {
                    "status": "healthy",
                    "plugins_loaded": self._managed_plugin_count(ctx.repo_id),
                    "languages_supported": len(self.supported_languages()),
                    "factory_enabled": self._use_factory,
                    "lazy_loading": self._lazy_load,
                }
            },
            "plugins": {},
            "errors": [],
        }
        try:
            health.update(
                {
                    "runtime_features": self.get_runtime_feature_status(ctx),
                    "graph_initialized": self.get_runtime_feature_status(ctx)["graph"]["status"]
                    == "available",
                }
            )
        except Exception:
            health["graph_initialized"] = False

        # Check plugin health
        for lang, plugin in self._lang_cache.items():
            try:
                plugin_health = {
                    "status": "healthy",
                    "class": plugin.__class__.__name__,
                    "semantic_enabled": getattr(plugin, "_enable_semantic", False),
                }
                if hasattr(plugin, "get_indexed_count"):
                    plugin_health["indexed_files"] = plugin.get_indexed_count()
            except Exception as e:
                plugin_health = {
                    "status": "error",
                    "error": "plugin_health_failed",
                    "exception_type": type(e).__name__,
                }
                health["errors"].append(f"Plugin {lang}: plugin_health_failed")

            health["plugins"][lang] = plugin_health

        # Determine overall health
        if len(health["errors"]) > 0:
            health["status"] = "degraded" if len(health["errors"]) < 3 else "unhealthy"

        return health

    @_semantic_operation
    def remove_file(self, ctx: RepoContext, path: Union[Path, str]) -> IndexResult:
        """Remove a file from all per-repo indexes."""
        path = self._input_path(ctx, path).resolve()
        logger.info(f"Removing file from index: {path}")

        # Evict from skip cache so a subsequent index_file() call is not skipped
        with self._file_cache_lock:
            self._file_cache.pop(str(path), None)

        primary_result = IndexResult(
            status=IndexResultStatus.ERROR,
            path=path,
            observed_hash=None,
            actual_hash=None,
            error="sqlite store unavailable",
        )

        try:
            _sem = self._get_semantic_indexer(ctx)
            if ctx.sqlite_store:
                from ..core.path_resolver import PathResolver

                path_resolver = PathResolver(repository_root=ctx.workspace_root)
                try:
                    relative_path = path_resolver.normalize_path(path)
                    removed = ctx.sqlite_store.remove_file(
                        relative_path, repository_id=self._sqlite_repository_id(ctx)
                    )
                    if removed:
                        primary_result = IndexResult(
                            status=IndexResultStatus.DELETED,
                            path=path,
                            observed_hash=None,
                            actual_hash=None,
                        )
                    else:
                        primary_result = IndexResult(
                            status=IndexResultStatus.NOT_FOUND,
                            path=path,
                            observed_hash=None,
                            actual_hash=None,
                            error="indexed file row not found",
                        )
                    # SQLite already retired the owned links. Looking them up again
                    # by chunk ID could delete a new owner's summary and vectors.
                    self._require_pending_vector_deletions_drained(ctx, _sem)
                except Exception as e:
                    logger.error(f"Error removing from SQLite: {type(e).__name__}")
                    primary_result = IndexResult(
                        status=IndexResultStatus.ERROR,
                        path=path,
                        observed_hash=None,
                        actual_hash=None,
                        error=str(e),
                    )

            # Remove from plugin fuzzy index if available
            try:
                plugin = self._match_plugin(ctx, path)
                if plugin and hasattr(plugin, "_indexer") and plugin._indexer:
                    plugin._indexer.remove_file(path)
            except RuntimeError as e:
                logger.debug("No plugin holds %s: %s", path, type(e).__name__)
            except Exception as e:
                logger.warning(f"Error removing from plugin index: {type(e).__name__}")

            # Update statistics
            if primary_result.status == IndexResultStatus.DELETED:
                self._operation_stats["deletions"] = self._operation_stats.get("deletions", 0) + 1
            return primary_result

        except Exception as e:
            logger.error(f"Error removing file {path}: {type(e).__name__}")
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=path,
                observed_hash=None,
                actual_hash=None,
                error=str(e),
            )

    @_semantic_operation
    def move_file(
        self,
        ctx: RepoContext,
        old_path: Union[Path, str],
        new_path: Union[Path, str],
        content_hash: Optional[str] = None,
    ) -> IndexResult:
        """Relocate a file in the per-repo index.

        SQLite path-update is the primary op; semantic re-embed is the shadow op, both
        wrapped in two_phase_commit so a semantic-indexer failure rolls SQLite back.

        Lock re-entry: callers inside the watcher loop already hold
        lock_registry.acquire(repo_id); the reentrant RLock makes any re-acquire here
        a no-op.  Callers outside the watcher loop must acquire the lock themselves.
        """
        old_path = self._input_path(ctx, old_path).resolve()
        new_path = self._input_path(ctx, new_path).resolve()
        logger.info(f"Moving file in index: {old_path} -> {new_path}")

        if not ctx.sqlite_store:
            # No SQLite — nothing to do
            self._operation_stats["moves"] = self._operation_stats.get("moves", 0) + 1
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=new_path,
                observed_hash=None,
                actual_hash=None,
                error="sqlite store unavailable",
            )

        from ..core.path_resolver import PathResolver

        workspace = ctx.workspace_root if ctx.workspace_root else None
        path_resolver = PathResolver(repository_root=workspace)
        try:
            old_relative = path_resolver.normalize_path(old_path)
            new_relative = path_resolver.normalize_path(new_path)
        except Exception as e:
            logger.error(
                f"Error normalizing paths for move {old_path} -> {new_path}: {type(e).__name__}"
            )
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=new_path,
                observed_hash=None,
                actual_hash=None,
                error=str(e),
            )

        store = ctx.sqlite_store
        repository_id = self._sqlite_repository_id(ctx)
        _sem = self._get_semantic_indexer(ctx)
        semantic_contract = (
            (self.get_semantic_summary_contract(ctx) or {}) if _sem is not None else {}
        )
        invalidation = store.plan_semantic_invalidation(
            old_relative,
            repository_id=repository_id,
            profile_id=_sem.semantic_profile.profile_id if _sem is not None else None,
            new_relative_path=new_relative,
            preserve_matching_summaries=True,
            capture_move_points=not ctx.staging,
            expected_summary_profile_id=semantic_contract.get("profile_id"),
            expected_prompt_fingerprint=semantic_contract.get("prompt_fingerprint"),
        )

        move_record: Dict[str, Any] = {}

        def _sqlite_primary() -> Tuple[str, str]:
            nonlocal content_hash
            if content_hash is None:
                content_hash = self._hash_file_bytes(new_path)
            if ctx.staging:
                previous = store.get_file_by_path(old_relative, repository_id)
                if previous is None:
                    raise FileNotFoundError(old_relative)
                self._clear_file_index_rows(store, previous["id"])
                with store._get_connection() as conn:
                    conn.execute(
                        "UPDATE files SET hash=NULL, content_hash=NULL WHERE id=?",
                        (previous["id"],),
                    )
            moved = store.move_file(
                old_relative,
                new_relative,
                repository_id=repository_id,
                content_hash=content_hash,
                # Only staged moves can be deferred later (#117).
                **({"move_record": move_record} if ctx.staging else {}),
                defer_vector_cleanup=(
                    not ctx.staging and _sem is None and getattr(self, "_semantic_enabled", False)
                ),
            )
            if not moved:
                raise FileNotFoundError(old_relative)
            return old_relative, new_relative

        def _semantic_shadow(_result: Tuple[str, str]) -> None:
            if _sem is not None:
                _sem.cleanup_stale_semantic_artifacts(
                    profile_id=_sem.semantic_profile.profile_id,
                    invalidation=invalidation,
                    sqlite_store=store,
                )

        def _sqlite_rollback(_result: Tuple[str, str]) -> None:
            try:
                store.move_file(
                    new_relative,
                    old_relative,
                    repository_id=repository_id,
                    content_hash=content_hash,
                )
                logger.info("Rolled back SQLite rename %s -> %s", new_relative, old_relative)
            except Exception as rb_exc:
                logger.error("Rollback failed for %s: %s", old_relative, type(rb_exc).__name__)

        try:
            two_phase_commit(
                primary_op=_sqlite_primary,
                shadow_op=_semantic_shadow,
                rollback=_sqlite_rollback,
            )
            if ctx.staging:
                with self._file_cache_lock:
                    self._file_cache.pop(str(old_path), None)
                    self._file_cache.pop(str(new_path), None)
                indexed = self.index_file(ctx, new_path, do_semantic=False)
                if is_grammar_unavailable_result(indexed):
                    # Keep the cause and language so a staged build can defer
                    # the language instead of failing (#117). The moved row is
                    # chunkless; the caller drops it with the rest of the
                    # language. Any other caller still sees an error. The move
                    # never happened as far as the generation is concerned, so
                    # its exact file_moves record goes too.
                    if move_record.get("id") is not None:
                        store.delete_file_move(move_record["id"])
                    with self._file_cache_lock:
                        self._file_cache.pop(str(old_path), None)
                        self._file_cache.pop(str(new_path), None)
                    return replace(indexed, path=new_path)
                if indexed.status != IndexResultStatus.INDEXED:
                    raise RuntimeError("Renamed committed content was not reindexed")
            semantic_stats = None
            if _sem is not None:
                try:
                    semantic_stats = self.rebuild_semantic_for_paths(ctx, [new_path])
                except Exception as exc:
                    # The SQLite move already committed. Signal destination
                    # closeout just as for a returned batch failure.
                    logger.warning("Rename semantic closeout failed: %s", type(exc).__name__)
                    semantic_stats = {"semantic_failed": 1, "semantic_stage": "failed"}
            if semantic_stats and (
                semantic_stats.get("semantic_failed") or semantic_stats.get("semantic_blocked")
            ):
                with self._file_cache_lock:
                    self._file_cache.pop(str(old_path), None)
                    self._file_cache.pop(str(new_path), None)
                return IndexResult(
                    status=IndexResultStatus.ERROR,
                    path=new_path,
                    observed_hash=None,
                    actual_hash=None,
                    error="Required semantic mutation did not complete",
                    semantic=semantic_stats,
                )
            deletion_error = self._finish_vector_deletions(ctx, new_path, _sem, semantic_stats)
            if deletion_error:
                with self._file_cache_lock:
                    self._file_cache.pop(str(old_path), None)
                    self._file_cache.pop(str(new_path), None)
                return deletion_error
            self._operation_stats["moves"] = self._operation_stats.get("moves", 0) + 1
            return IndexResult(
                status=IndexResultStatus.MOVED,
                path=new_path,
                observed_hash=None,
                actual_hash=None,
                semantic=semantic_stats,
            )
        except FileNotFoundError:
            return IndexResult(
                status=IndexResultStatus.NOT_FOUND,
                path=old_path,
                observed_hash=None,
                actual_hash=None,
                error="indexed source row not found",
            )
        except TwoPhaseCommitError as exc:
            err = IndexingError(f"Atomic move failed {old_path} -> {new_path}: {exc}")
            record_handled_error(__name__, err)
            raise err from exc
        except Exception as e:
            logger.error(f"Error moving file {old_path} -> {new_path}: {type(e).__name__}")
            with self._file_cache_lock:
                self._file_cache.pop(str(old_path), None)
                self._file_cache.pop(str(new_path), None)
            return IndexResult(
                status=IndexResultStatus.ERROR,
                path=new_path,
                observed_hash=None,
                actual_hash=None,
                error=str(e),
            )

    async def cross_repo_symbol_search(
        self,
        contexts: List[RepoContext],
        symbol: str,
        languages: Optional[List[str]] = None,
        max_repositories: int = 10,
    ) -> Dict[str, Any]:
        """Fan symbol-lookup across the provided repo contexts."""
        if not self._cross_repo_coordinator:
            raise RuntimeError(
                "Cross-repository search not enabled. Set MCP_ENABLE_MULTI_REPO=true"
            )

        repositories = [ctx.repo_id for ctx in contexts]
        scope = SearchScope(
            repositories=repositories,
            languages=languages,
            max_repositories=max_repositories,
            priority_order=True,
        )

        try:
            if not contexts or not all(
                self._multi_repo_manager._query_ready(
                    ctx.repo_id, ctx.sqlite_store.registry_binding
                )
                for ctx in contexts
            ):
                raise RuntimeError("Cross-repository context is no longer current")
            result = await self._cross_repo_coordinator.search_symbol(symbol, scope)
            if not all(
                self._multi_repo_manager._query_ready(
                    ctx.repo_id, ctx.sqlite_store.registry_binding
                )
                for ctx in contexts
            ):
                raise RuntimeError("Cross-repository context changed during query")
            return {
                "query": result.query,
                "total_results": result.total_results,
                "repositories_searched": result.repositories_searched,
                "search_time": result.search_time,
                "results": result.results,
                "repository_stats": result.repository_stats,
                "deduplication_stats": result.deduplication_stats,
                **(
                    {
                        "code": result.code,
                        "safe_fallback": result.safe_fallback,
                        "repository_errors": result.repository_errors,
                    }
                    if result.code
                    else {}
                ),
            }
        except Exception as e:
            logger.error(f"Cross-repository symbol search failed: {type(e).__name__}")
            return {
                "query": symbol,
                "total_results": 0,
                "repositories_searched": 0,
                "search_time": 0.0,
                "results": [],
                "repository_stats": {},
                "deduplication_stats": {},
                "error": "Cross-repository query unavailable",
                "code": "index_unavailable",
                "safe_fallback": "native_search",
            }

    async def cross_repo_code_search(
        self,
        contexts: List[RepoContext],
        query: str,
        languages: Optional[List[str]] = None,
        semantic: bool = False,
        max_repositories: int = 10,
    ) -> Dict[str, Any]:
        """Fan code-search across the provided repo contexts."""
        if not self._cross_repo_coordinator:
            raise RuntimeError(
                "Cross-repository search not enabled. Set MCP_ENABLE_MULTI_REPO=true"
            )

        repositories = [ctx.repo_id for ctx in contexts]
        scope = SearchScope(
            repositories=repositories,
            languages=languages,
            max_repositories=max_repositories,
            priority_order=True,
        )

        try:
            if not contexts or not all(
                self._multi_repo_manager._query_ready(
                    ctx.repo_id, ctx.sqlite_store.registry_binding
                )
                for ctx in contexts
            ):
                raise RuntimeError("Cross-repository context is no longer current")
            result = await self._cross_repo_coordinator.search_code(query, scope, semantic)
            if not all(
                self._multi_repo_manager._query_ready(
                    ctx.repo_id, ctx.sqlite_store.registry_binding
                )
                for ctx in contexts
            ):
                raise RuntimeError("Cross-repository context changed during query")

            # Convert to dictionary format for MCP tools
            return {
                "query": result.query,
                "total_results": result.total_results,
                "repositories_searched": result.repositories_searched,
                "search_time": result.search_time,
                "results": result.results,
                "repository_stats": result.repository_stats,
                "deduplication_stats": result.deduplication_stats,
                **(
                    {
                        "code": result.code,
                        "safe_fallback": result.safe_fallback,
                        "repository_errors": result.repository_errors,
                    }
                    if result.code
                    else {}
                ),
            }
        except Exception as e:
            logger.error(f"Cross-repository code search failed: {type(e).__name__}")
            return {
                "query": query,
                "total_results": 0,
                "repositories_searched": 0,
                "search_time": 0.0,
                "results": [],
                "repository_stats": {},
                "deduplication_stats": {},
                "error": "Cross-repository query unavailable",
                "code": "index_unavailable",
                "safe_fallback": "native_search",
            }

    async def get_cross_repo_statistics(self, contexts: List[RepoContext]) -> Dict[str, Any]:
        """Aggregate statistics across the provided repo contexts."""
        if not self._cross_repo_coordinator:
            return {
                "enabled": False,
                "message": "Cross-repository search not enabled. Set MCP_ENABLE_MULTI_REPO=true",
            }

        try:
            stats = await self._cross_repo_coordinator.get_search_statistics()
            stats["enabled"] = True
            return stats
        except Exception as e:
            logger.error(f"Failed to get cross-repository statistics: {type(e).__name__}")
            return {
                "enabled": True,
                "error": "Cross-repository statistics unavailable",
                "code": "index_unavailable",
                "safe_fallback": "native_search",
                "total_repositories": 0,
                "total_files": 0,
                "total_symbols": 0,
                "languages": [],
                "repository_details": [],
            }

    def _ensure_graph_initialized(
        self, file_paths: Optional[List[str]] = None, ctx: Optional[RepoContext] = None
    ) -> bool:
        """
        Ensure graph components are initialized.

        Args:
            file_paths: Optional list of files to build graph from

        Returns:
            True if graph is initialized, False otherwise
        """
        if not CHUNKER_AVAILABLE:
            logger.warning("Graph features not available: TreeSitter Chunker not installed")
            return False

        if ctx is None:
            logger.warning("Graph features require a repository context")
            return False

        key = self._graph_key(ctx)
        state = self._graph_state.get(key)

        if state is not None and state.analyzer is not None and file_paths is None:
            return True

        try:
            # Initialize graph builder
            if self._graph_builder is None:
                self._graph_builder = XRefAdapter()

            # Build graph from files
            if file_paths:
                nodes, edges = self._graph_builder.build_graph(file_paths)
                self._graph_state[key] = _GraphState(
                    analyzer=GraphAnalyzer(nodes, edges),
                    selector=ContextSelector(nodes, edges),
                    nodes=nodes,
                    edges=edges,
                )

                logger.info(f"Graph initialized: {len(nodes)} nodes, {len(edges)} edges")
                return True
            else:
                # No files provided and not initialized
                return False

        except Exception as e:
            logger.error(f"Failed to initialize graph: {type(e).__name__}")
            return False

    def graph_search(
        self,
        ctx: RepoContext,
        query: str,
        expansion_radius: int = 1,
        max_context_nodes: int = 50,
        semantic: bool = False,
        limit: int = 20,
    ) -> Iterable[Dict[str, Any]]:
        """Search with graph-based context expansion within ctx.repo_id."""
        # First, perform regular search
        search_results = list(self.search(ctx, query, semantic=semantic, limit=limit))

        if not search_results:
            return

        # Try to expand with graph context
        graph_state = self._graph_state.get(self._graph_key(ctx))
        if graph_state and graph_state.selector:
            try:
                context_nodes = graph_state.selector.expand_search_results(
                    search_results, expansion_radius, max_context_nodes
                )

                # Add context nodes as additional results
                for node in context_nodes:
                    # Check if already in results
                    already_included = any(r.get("file") == node.file_path for r in search_results)
                    if not already_included:
                        yield {
                            "file": node.file_path,
                            "line": node.line_start or 1,
                            "snippet": f"Context: {node.symbol or node.kind}",
                            "score": node.score,
                            "language": node.language,
                            "context": True,
                        }
            except Exception as e:
                logger.error(f"Error expanding search with graph: {type(e).__name__}")

        # Yield original results
        for result in search_results:
            yield result

    def get_context_for_symbols(
        self,
        ctx: RepoContext,
        symbols: List[str],
        radius: int = 2,
        budget: int = 200,
        weights: Optional[Dict[str, float]] = None,
    ) -> Optional[GraphCutResult]:
        """Budgeted graph-cut over the symbols' neighborhood within ctx.repo_id.

        Args:
            ctx: Repository context
            symbols: Symbol names to find context for
            radius: Maximum distance from symbols
            budget: Maximum number of nodes in context
            weights: Scoring weights

        Returns:
            GraphCutResult or None if graph not available
        """
        graph_state = self._graph_state.get(self._graph_key(ctx))
        if not graph_state or not graph_state.selector:
            logger.warning("Context selector not initialized")
            return None

        try:
            # Find nodes matching symbols
            seed_nodes = []
            for node in graph_state.nodes:
                if node.symbol in symbols:
                    seed_nodes.append(node.id)

            if not seed_nodes:
                logger.warning("No graph nodes found for requested symbols")
                return None

            # Select context
            result = graph_state.selector.select_context(
                seeds=seed_nodes, radius=radius, budget=budget, weights=weights
            )

            return result

        except Exception as e:
            logger.error(f"Error getting context for symbols: {type(e).__name__}")
            return None

    def find_symbol_dependencies(
        self, ctx: RepoContext, symbol: str, max_depth: int = 3
    ) -> List[Dict[str, Any]]:
        """Outgoing dependency walk from symbol within ctx.repo_id.

        Returns:
            List of dependent symbols with metadata
        """
        graph_state = self._graph_state.get(self._graph_key(ctx))
        if not graph_state or not graph_state.analyzer:
            logger.warning("Graph analyzer not initialized")
            return []

        try:
            # Find node with this symbol
            node_id = None
            for node in graph_state.nodes:
                if node.symbol == symbol:
                    node_id = node.id
                    break

            if not node_id:
                logger.warning("Requested symbol not found in graph")
                return []

            # Get dependencies
            deps = graph_state.analyzer.find_dependencies(node_id, max_depth)

            # Convert to dict format
            return [
                {
                    "symbol": dep.symbol,
                    "file": dep.file_path,
                    "kind": dep.kind,
                    "language": dep.language,
                    "line": dep.line_start,
                }
                for dep in deps
            ]

        except Exception as e:
            logger.error("Dependency lookup failed (%s)", type(e).__name__)
            return []

    def find_symbol_dependents(
        self, ctx: RepoContext, symbol: str, max_depth: int = 3
    ) -> List[Dict[str, Any]]:
        """Incoming dependent walk into symbol within ctx.repo_id."""
        graph_state = self._graph_state.get(self._graph_key(ctx))
        if not graph_state or not graph_state.analyzer:
            logger.warning("Graph analyzer not initialized")
            return []

        try:
            # Find node with this symbol
            node_id = None
            for node in graph_state.nodes:
                if node.symbol == symbol:
                    node_id = node.id
                    break

            if not node_id:
                logger.warning("Requested symbol not found in graph")
                return []

            # Get dependents
            dependents = graph_state.analyzer.find_dependents(node_id, max_depth)

            # Convert to dict format
            return [
                {
                    "symbol": dep.symbol,
                    "file": dep.file_path,
                    "kind": dep.kind,
                    "language": dep.language,
                    "line": dep.line_start,
                }
                for dep in dependents
            ]

        except Exception as e:
            logger.error("Dependent lookup failed (%s)", type(e).__name__)
            return []

    def get_code_hotspots(self, ctx: RepoContext, top_n: int = 10) -> List[Dict[str, Any]]:
        """Highest-centrality symbols in the per-repo call graph.

        Returns:
            List of hotspot information
        """
        graph_state = self._graph_state.get(self._graph_key(ctx))
        if not graph_state or not graph_state.analyzer:
            logger.warning("Graph analyzer not initialized")
            return []

        try:
            hotspots = graph_state.analyzer.get_hotspots(top_n)

            return [
                {
                    "symbol": node.symbol,
                    "file": node.file_path,
                    "kind": node.kind,
                    "language": node.language,
                    "line": node.line_start,
                    "score": node.score,
                }
                for node in hotspots
            ]

        except Exception as e:
            logger.error(f"Error getting hotspots: {type(e).__name__}")
            return []
