"""MCP tool handler functions — one async def per tool.

Each handler resolves a RepoContext via RepoResolver from the tool's path/repository
argument or the MCP_WORKSPACE_ROOT default, then delegates to the dispatcher.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import threading
import time
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Sequence

import anyio
import mcp.types as types

from mcp_server.cli.bootstrap import _allowed_roots, _path_within_allowed, validate_index
from mcp_server.cli.task_reindex import (
    _file_mutation_count,
    _record_reindexed_files,
    reindex_failure_effect,
    run_reindex_task,
    staged_reindex_failure_effect,
)
from mcp_server.cli.task_write_summaries import (
    REBUILD_IN_PROGRESS,
    SUMMARY_PASS_LIMIT,
    WRITER_BUSY,
    run_write_summaries_task,
    summary_write_refusal,
)
from mcp_server.client import (
    ClientValidationError,
    build_search_options,
    current_readiness,
    execute_search_service,
)
from mcp_server.client_types import SEARCH_ERROR_LABELS
from mcp_server.config.index_config import INDEXING_DISABLED
from mcp_server.core.parse_failures import shown_names
from mcp_server.core.repo_context import RepoContext
from mcp_server.core.repo_resolver import (
    NO_INDEX_IN_SERVICE,
    RepoResolver,
    RepositoryMutationDisabled,
    RepositoryMutationNeedsRebuild,
    RepositoryMutationOwnerChanged,
    kept_index_note,
    run_repository_mutation,
)
from mcp_server.dispatcher.protocol import DispatcherProtocol, RoleRequest
from mcp_server.dispatcher.simple_dispatcher import REINDEX_UNSUPPORTED, SimpleDispatcher
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadiness,
    RepositoryReadinessState,
    published_grammar_degradation,
    readiness_queryable,
    readiness_serving_stale,
    readiness_snapshot,
    readiness_snapshot_context,
    renewed_readiness_snapshot,
)
from mcp_server.indexing.source_metadata import normalize_friction_category
from mcp_server.indexing.summary_decisions import SummaryWork
from mcp_server.security.path_allowlist import configured_roots, may_show, nothing_found

if TYPE_CHECKING:
    from mcp_server.storage.git_index_manager import GitAwareIndexManager, IndexSyncResult

logger = logging.getLogger(__name__)

DEBUG_MODE = os.getenv("MCP_DEBUG", "0") == "1"
_RECOVERABLE_REINDEX_STATES = frozenset(
    {
        RepositoryReadinessState.MISSING_INDEX,
        RepositoryReadinessState.INDEX_EMPTY,
        RepositoryReadinessState.STALE_COMMIT,
        RepositoryReadinessState.CORRUPT_SQLITE,
        RepositoryReadinessState.MISSING_SCHEMA,
        RepositoryReadinessState.MISSING_PROVENANCE,
        # CHUNKERSAFE Lane A: a scheme-mismatched or mid-rebuild index is a
        # recoverable dead-end -- readiness tells the operator to reindex, so
        # reindex must actually run the staged full rebuild for these states.
        RepositoryReadinessState.SCHEME_MISMATCH,
        RepositoryReadinessState.INDEX_REBUILDING,
    }
)


def _looks_like_path(x: str) -> bool:
    """True when x is path-shaped (contains separator or resolves to existing entity).

    Returns False for plain repo names/aliases with no path separators.
    Contract consumed verbatim by SL-3.
    """
    if not x:
        return False
    if "/" in x or "\\" in x:
        return True
    try:
        return Path(x).exists()
    except Exception:
        return False


def _is_exact_registered_selector(readiness: Optional[RepositoryReadiness]) -> bool:
    return bool(
        readiness is not None
        and readiness.repository_id is not None
        and readiness.requested_path is None
    )


def _repository_selector_path(
    repository: Optional[str],
    readiness: Optional[RepositoryReadiness],
) -> Optional[Path]:
    """Return only selectors that need filesystem sandbox validation."""
    if not repository or not _looks_like_path(repository):
        return None
    if _is_exact_registered_selector(readiness):
        return None
    if readiness is not None and readiness.state == RepositoryReadinessState.AMBIGUOUS_SELECTOR:
        return None
    return Path(repository)


def _ensure_response(data: Any) -> str:
    """Ensure response is never empty and always valid JSON."""
    if data is None:
        data = {"status": "empty", "message": "No data returned"}
    try:
        response = json.dumps(data, indent=2)
        if DEBUG_MODE:
            logger.info(f"MCP Response: {response[:200]}...")
        if len(response) < 10:
            response = json.dumps(
                {"status": "minimal", "original": str(data), "timestamp": time.time()},
                indent=2,
            )
        return response
    except Exception as e:
        return json.dumps(
            {"error": "Response serialization failed", "details": str(e), "timestamp": time.time()},
            indent=2,
        )


def _json_text_response(data: Any) -> list[types.TextContent]:
    return [types.TextContent(type="text", text=_ensure_response(data))]


_WORKSPACE_PREFIX = "PathUtils.get_workspace_root() / "


def _may_show_hit(path: Any, workspace_root: Optional[str]) -> bool:
    """Whether MCP_ALLOWED_ROOTS lets an answer include this hit, however it was selected."""
    return may_show(str(path or "").removeprefix(_WORKSPACE_PREFIX), workspace_root)


def _translate_path(path: str, workspace_root: Optional[str] = None) -> str:
    """Resolve relative hits only against the checkout that produced them."""
    if not path:
        return ""
    relative = path.removeprefix(_WORKSPACE_PREFIX)
    if Path(relative).is_absolute():
        return relative
    root = Path(workspace_root) if workspace_root else Path.cwd()
    full_path = root / relative
    return str(full_path) if full_path.exists() else relative


def _normalize_friction_categories_argument(value: Any) -> list[str]:
    if value in (None, "", []):
        return []
    raw_categories: list[str]
    if isinstance(value, str):
        raw_categories = [item.strip() for item in value.split(",") if item.strip()]
    elif isinstance(value, list):
        raw_categories = [str(item).strip() for item in value if str(item).strip()]
    else:
        raise ValueError("friction_categories must be a string or array of strings")
    return [normalize_friction_category(category) for category in raw_categories]


def _normalize_string_list_argument(value: Any, name: str) -> list[str]:
    if value in (None, "", []):
        return []
    raw_items: list[str]
    if isinstance(value, str):
        raw_items = [item.strip() for item in value.split(",") if item.strip()]
    elif isinstance(value, list):
        raw_items = [str(item).strip() for item in value if str(item).strip()]
    else:
        raise ValueError(f"{name} must be a string or array of strings")
    return sorted(set(raw_items), key=str.lower)


def _query_target(path_arg: Optional[str]) -> str:
    return path_arg or os.environ.get("MCP_WORKSPACE_ROOT", "") or str(Path.cwd())


def _resolve_ctx(
    repo_resolver: RepoResolver,
    path_arg: Optional[str],
) -> Optional[RepoContext]:
    """Resolve a RepoContext from path_arg or MCP_WORKSPACE_ROOT fallback.

    Mutating callers gate on ``readiness.ready`` before calling this; query
    callers also accept a published generation served during a rebuild (#145).
    """
    readiness = _classify_ctx(repo_resolver, path_arg)
    if readiness is not None and not readiness_queryable(readiness):
        return None

    target = _query_target(path_arg)
    try:
        return (
            repo_resolver.resolve_ready(target)
            if isinstance(repo_resolver, RepoResolver)
            else repo_resolver.resolve(target)
        )
    except Exception as exc:
        logger.debug("RepoResolver.resolve(%s) failed: %s", target, type(exc).__name__)
        return None


def _classify_ctx(
    repo_resolver: RepoResolver,
    path_arg: Optional[str],
) -> Optional[RepositoryReadiness]:
    """Classify a tool repository/path target when the resolver supports it."""
    target = _query_target(path_arg)
    classifier = getattr(repo_resolver, "classify", None)
    if not callable(classifier):
        return None
    try:
        readiness = classifier(target)
    except Exception as exc:
        logger.debug("RepoResolver.classify(%s) failed: %s", target, type(exc).__name__)
        return RepositoryReadiness(
            state=RepositoryReadinessState.UNREGISTERED_REPOSITORY,
            requested_path=str(target),
            remediation="Provide a valid registered repository ID, name, or path.",
        )
    return readiness if isinstance(readiness, RepositoryReadiness) else None


def _unsupported_worktree_response(readiness: RepositoryReadiness) -> list[types.TextContent]:
    return _json_text_response(
        {
            "results": [],
            "code": readiness.code,
            "readiness": readiness.to_dict(),
            "message": "Repository path is an unsupported sibling worktree.",
        }
    )


def _index_unavailable_response(
    readiness: RepositoryReadiness,
    tool: str,
    *,
    query: Optional[str] = None,
    symbol: Optional[str] = None,
) -> list[types.TextContent]:
    response: dict[str, Any] = {
        "error": "Index unavailable",
        "code": "index_unavailable",
        "tool": tool,
        "safe_fallback": "native_search",
        "readiness": readiness.to_dict(),
        "message": "Indexed search is available only when repository readiness is ready.",
        "remediation": readiness.remediation,
    }
    if query is not None:
        response["query"] = query
    if symbol is not None:
        response["symbol"] = symbol
    return _json_text_response(response)


def _rebuild_in_progress_response(
    tool: str, readiness: Optional[RepositoryReadiness] = None, **extra: Any
) -> list[types.TextContent]:
    """Refuse a persistent index write while a staged rebuild runs (#145).

    Reads keep being served from the published generation, but anything
    written to it now would vanish when the rebuild publishes.
    """
    return _json_text_response(
        summary_write_refusal(
            REBUILD_IN_PROGRESS,
            tool,
            readiness=readiness.to_dict() if readiness is not None else None,
            **extra,
        )
    )


def _writer_busy_response(
    tool: str, readiness: Optional[RepositoryReadiness] = None, **extra: Any
) -> list[types.TextContent]:
    """Another writer held the lock at a write; no rebuild runs; retryable (#145)."""
    return _json_text_response(
        summary_write_refusal(
            WRITER_BUSY,
            tool,
            readiness=readiness.to_dict() if readiness is not None else None,
            **extra,
        )
    )


def _write_fence(repo_resolver: Any, ctx: Optional[RepoContext]) -> Any:
    """The persistence-point fence for ctx's published generation, if available (#145)."""
    if isinstance(repo_resolver, RepoResolver) and ctx is not None:
        return repo_resolver.write_fence(ctx)
    return None


def _lazy_write_fence(repo_resolver: Any, readiness: Any) -> tuple[bool, Any]:
    """Return ``(enqueue_allowed, fence)`` for lazy summaries of a served query.

    The fence binds each queued entry to the registration and generation the
    query read, so a staged rebuild that begins before the summary is stored
    drops it (#145). With a resolver but no resolvable generation, nothing is
    enqueued.
    """
    if not isinstance(repo_resolver, RepoResolver):
        return True, None
    repo_id = readiness.get("repository_id") if isinstance(readiness, dict) else None
    try:
        info = repo_resolver._registry.get(repo_id) if repo_id else None
    except Exception:
        info = None
    if info is None:
        return False, None
    return True, repo_resolver.generation_write_fence(repo_id, info, Path(info.path))


def _write_blocked(repo_resolver: Any, ctx: Optional[RepoContext]) -> bool:
    """True when a staged build fenced, or replaced, ctx's published generation."""
    return isinstance(repo_resolver, RepoResolver) and not repo_resolver.accepts_writes(ctx)


def _resolution_transition_response(
    tool: str, current: Optional[RepositoryReadiness] = None
) -> list[types.TextContent]:
    """Refuse because the repository changed under the request, naming its state if known."""
    remediation = "Re-check repository readiness and rebuild or refresh the index."
    if current is not None:
        remediation = "Retry the request." if current.ready else current.remediation or remediation
    return _json_text_response(
        {
            "error": "Index unavailable",
            "code": "index_unavailable",
            "tool": tool,
            "safe_fallback": "native_search",
            "mutation_performed": False,
            "readiness": current.to_dict() if current is not None else {"ready": False},
            "message": "Repository context changed during this request; re-check readiness.",
            "remediation": remediation,
        }
    )


def _secondary_readiness_refusal_response(
    readiness: RepositoryReadiness,
    tool: str,
) -> list[types.TextContent]:
    response: dict[str, Any] = {
        "results": [],
        "code": readiness.code,
        "tool": tool,
        "readiness": readiness.to_dict(),
        "message": f"{tool} is available only when repository readiness is ready.",
        "remediation": readiness.remediation,
    }
    if tool == "reindex":
        response["mutation_performed"] = False
    else:
        response["persisted"] = False
    return _json_text_response(response)


def _semantic_not_ready_response(
    semantic_readiness: Any,
    *,
    query: str,
) -> list[types.TextContent]:
    response: dict[str, Any] = {
        "results": [],
        "code": "semantic_not_ready",
        "query": query,
        "semantic_requested": True,
        "semantic_source": "semantic",
        "semantic_profile_id": semantic_readiness.profile_id,
        "semantic_collection_name": semantic_readiness.collection_name,
        "semantic_fallback_status": "refused_not_ready",
        "semantic_readiness": semantic_readiness.to_dict(),
        "message": "Semantic search requested, but enriched semantic vectors are not ready.",
        "remediation": semantic_readiness.remediation,
    }
    return _json_text_response(response)


def _from_current_generation(tool: str):
    """Run a read-only query handler, and once more if its index or checkout changed.

    The handler then returns None. One git observation per checkout admits a run
    and builds its context; only the post-query recheck observes git again (#145).
    """

    def decorate(handler):
        @functools.wraps(handler)
        async def wrapper(**kwargs):
            with readiness_snapshot():
                response = await handler(**kwargs)
            if response is None:
                with renewed_readiness_snapshot():
                    response = await handler(**kwargs)
            if response is None:
                target = _query_target((kwargs["arguments"] or {}).get("repository"))
                current = current_readiness(kwargs["repo_resolver"], target)
                response = _resolution_transition_response(tool, current)
            return response

        return wrapper

    return decorate


@_from_current_generation("symbol_lookup")
async def handle_symbol_lookup(
    *,
    arguments: dict,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver,
    sqlite_store: Any = None,
) -> Optional[Sequence[types.TextContent]]:
    symbol = (arguments or {}).get("symbol")
    if not symbol:
        return [
            types.TextContent(
                type="text",
                text=_ensure_response(
                    {"error": "Missing parameter", "details": "'symbol' parameter is required"}
                ),
            )
        ]

    repository = (arguments or {}).get("repository")
    readiness = _classify_ctx(repo_resolver, repository)
    repository_path = _repository_selector_path(repository, readiness)
    if repository_path is not None:
        allowed = _allowed_roots()
        if not _path_within_allowed(repository_path, allowed):
            return _json_text_response(
                {
                    "error": "Path outside allowed roots",
                    "code": "path_outside_allowed_roots",
                    "path": str(repository_path.resolve()),
                    "allowed_roots": [str(r) for r in allowed],
                    "hint": "Set MCP_ALLOWED_ROOTS using the OS path separator to expand the allowlist.",
                }
            )

    if readiness is not None and not readiness_queryable(readiness):
        return _index_unavailable_response(readiness, "symbol_lookup", symbol=symbol)

    ctx = _resolve_ctx(repo_resolver, repository)
    if ctx is None and isinstance(repo_resolver, RepoResolver):
        return None

    try:
        if ctx is not None:
            result = dispatcher.lookup(ctx, symbol)
        else:
            # Fallback: call without ctx for pre-SL-1 compatibility
            result = dispatcher.lookup(symbol)  # type: ignore[call-arg]
    except Exception:
        if (
            isinstance(repo_resolver, RepoResolver)
            and ctx is not None
            and repo_resolver.fresh_query_readiness(ctx, readiness) is None
        ):
            return None
        raise

    if isinstance(repo_resolver, RepoResolver) and ctx is not None:
        readiness = repo_resolver.fresh_query_readiness(ctx, readiness)
        if readiness is None:
            return None

    registered_path = getattr(readiness, "registered_path", None)
    defined_in = (
        result.get("defined_in", "")
        if isinstance(result, dict)
        else getattr(result, "defined_in", "")
    )
    if result and _may_show_hit(defined_in, registered_path):
        translated_path = _translate_path(defined_in, registered_path)
        line = result.get("line") if isinstance(result, dict) else getattr(result, "line", None)
        response_data: dict = {
            "symbol": (
                result.get("symbol")
                if isinstance(result, dict)
                else getattr(result, "symbol", symbol)
            ),
            "kind": (
                result.get("kind") if isinstance(result, dict) else getattr(result, "kind", None)
            ),
            "language": (
                result.get("language")
                if isinstance(result, dict)
                else getattr(result, "language", None)
            ),
            "signature": (
                result.get("signature")
                if isinstance(result, dict)
                else getattr(result, "signature", None)
            ),
            "doc": result.get("doc") if isinstance(result, dict) else getattr(result, "doc", None),
            "defined_in": translated_path,
            "line": line,
            "span": (
                result.get("span") if isinstance(result, dict) else getattr(result, "span", None)
            ),
        }
        if line and translated_path:
            offset = line - 1
            response_data["_usage_hint"] = (
                f"To view definition: Read(file_path='{translated_path}', offset={offset}, limit=20)"
            )
        if readiness is not None and readiness_serving_stale(readiness):
            response_data["readiness"] = readiness.to_dict()
            response_data["note"] = _stale_note(readiness.to_dict())
        if readiness is not None and readiness.coverage_degraded:
            # Another definition may be in a file that is missing or incomplete.
            _add_coverage(response_data, readiness.coverage)
        return [types.TextContent(type="text", text=_ensure_response(response_data))]
    else:
        response_data = {
            "result": "not_found",
            "symbol": symbol,
            "message": nothing_found(f"Symbol '{symbol}' not found in index"),
        }
        if readiness is not None:
            response_data["readiness"] = readiness.to_dict()
            if readiness_serving_stale(readiness):
                response_data["note"] = _stale_note(readiness.to_dict())
            if readiness.coverage_degraded:
                # The symbol may live in a language this generation left out
                # because its grammar was unavailable (#117), or in a file its
                # plugin could not parse (#208).
                _add_coverage(response_data, readiness.coverage)
        if sqlite_store is not None:
            validation_result = validate_index(sqlite_store, Path.cwd())
            if not validation_result["valid"]:
                response_data["index_issues"] = validation_result["issues"]
                response_data["suggestion"] = "Index may be stale. Run 'reindex' tool."
        return [types.TextContent(type="text", text=_ensure_response(response_data))]


def _stale_note(readiness: dict) -> str:
    """Explain results served from an older published generation (#145)."""
    indexed = str(readiness.get("last_indexed_commit") or "unknown")[:12]
    target = str((readiness.get("rebuild") or {}).get("target_commit") or "a newer commit")[:12]
    return (
        f"Results reflect the published index at commit {indexed}; a rebuild for "
        f"{target} is in progress (readiness stale_commit)."
    )


def _coverage_note(coverage: dict) -> str:
    unparsed = coverage.get("incomplete_file_count") or 0
    languages = ", ".join(coverage.get("unavailable_languages") or [])
    parts = []
    if languages or not unparsed:
        parts.append(
            f"files in {languages or 'unknown'} are not indexed because "
            "their tree-sitter grammars are unavailable, so results never include them."
        )
    if unparsed:
        files = [item["file"] for item in coverage.get("incomplete_files") or []]
        parts.append(_unparsed_note(files, unparsed))
    return "Index coverage is degraded: " + " Also, ".join(parts)


def _unparsed_note(files: Sequence[str], count: int) -> str:
    names = shown_names(files, count)
    return (
        f"{count} file(s) could not be parsed{f' ({names})' if names else ''}. Text search "
        "covers them, but their symbols and semantic search results are missing or incomplete."
    )


def _add_coverage(response: dict, coverage: Optional[dict]) -> None:
    """Say in an answer what the index lacks, after any note already there."""
    note = _coverage_note(coverage or {})
    if coverage and coverage.get("incomplete_files"):
        # Every answer repeats this, so it lists a few files; ``get_status`` has more.
        coverage = {**coverage, "incomplete_files": coverage["incomplete_files"][:5]}
    response["coverage"] = coverage
    if isinstance(response.get("readiness"), dict):
        response["readiness"] = {**response["readiness"], "coverage": coverage}
    response["note"] = f"{response['note']}; {note}" if response.get("note") else note


def _add_unparsed(response: dict, repo_resolver: Any, ctx: Any, target: Path) -> None:
    """Name the files at or below ``target`` that a scoped reindex could not parse (#208)."""
    if ctx is None or not isinstance(repo_resolver, RepoResolver):
        return
    index_path = repo_resolver.classify(ctx.repo_id).index_path
    marker = published_grammar_degradation(Path(index_path)) if index_path else None
    files = [
        entry["path"]
        for entry in (marker or {}).get("files", ())
        if _path_within_allowed(ctx.workspace_root / entry["path"], [target])
        and may_show(entry["path"], ctx.workspace_root)
    ]
    if files:
        response["incomplete_file_count"] = len(files)
        response["note"] = _unparsed_note(files, len(files))


async def handle_search_code(
    *,
    arguments: dict,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver,
    sqlite_store: Any = None,
    indexing_thread: Any = None,
    lazy_summarizer: Any = None,
) -> Sequence[types.TextContent]:
    query = (arguments or {}).get("query")
    if not query:
        return [
            types.TextContent(
                type="text",
                text=_ensure_response(
                    {"error": "Missing parameter", "details": "'query' parameter is required"}
                ),
            )
        ]

    repository = (arguments or {}).get("repository")
    # Reserve 250 ms for the fresh generation check and response serialization.
    search_timeout = 10.0
    role_deadline = time.monotonic() + search_timeout - 0.25
    # One git observation per checkout for admission and context creation,
    # carried into the executor thread; the service rechecks once, fresh,
    # after the query (#145).
    request_context = readiness_snapshot_context()
    selector_readiness = request_context.run(_classify_ctx, repo_resolver, repository)

    repository_path = _repository_selector_path(repository, selector_readiness)
    if repository_path is not None:
        allowed = _allowed_roots()
        if not _path_within_allowed(repository_path, allowed):
            return [
                types.TextContent(
                    type="text",
                    text=_ensure_response(
                        {
                            "error": "Path outside allowed roots",
                            "code": "path_outside_allowed_roots",
                            "path": str(repository_path.resolve()),
                            "allowed_roots": [str(r) for r in allowed],
                            "hint": "Set MCP_ALLOWED_ROOTS using the OS path separator to expand the allowlist.",
                        }
                    ),
                )
            ]

    try:
        if "role" in arguments and arguments["role"] is None:
            raise ClientValidationError("Invalid query", "Invalid search role")
        options = build_search_options(
            role=arguments.get("role"),
            query=query,
            repository=repository,
            semantic=(arguments or {}).get("semantic", False),
            fuzzy=(arguments or {}).get("fuzzy", False),
            limit=(arguments or {}).get("limit", 20),
            source_type=(arguments or {}).get("source_type"),
            friction_categories=(arguments or {}).get("friction_categories"),
            history_labels=(arguments or {}).get("history_labels"),
            history_repos=(arguments or {}).get("history_repos"),
            include_source_metadata=bool((arguments or {}).get("include_source_metadata", False)),
        )
    except ClientValidationError as exc:
        payload = {"error": exc.error, "details": exc.details}
        if exc.allowed_categories:
            payload["details"] = "Use only the listed friction categories."
            payload["allowed_categories"] = exc.allowed_categories
        return _json_text_response(payload)
    except ValueError:
        return _json_text_response(
            {
                "error": "Invalid search source filters",
                "details": "Check the source type and filter arguments.",
            }
        )

    # Bind the optional queue to the same admitted store as the search.
    # Its process-wide writer may have been created for a different repository.
    from mcp_server.indexing.summarization import LazyChunkWriter

    lazy_ctx = None
    if isinstance(lazy_summarizer, LazyChunkWriter) and isinstance(repo_resolver, RepoResolver):
        lazy_ctx = request_context.run(_resolve_ctx, repo_resolver, repository)
        sqlite_store = lazy_ctx.sqlite_store if lazy_ctx else None

    cancel = threading.Event()
    role_request = RoleRequest(role_deadline, cancel.is_set)
    try:
        result = await asyncio.wait_for(
            asyncio.get_event_loop().run_in_executor(
                None,
                lambda: request_context.run(
                    execute_search_service,
                    **({"role_request": role_request} if options.role is not None else {}),
                    dispatcher=dispatcher,
                    repo_resolver=repo_resolver,
                    options=options,
                    cancelled=cancel.is_set,
                ),
            ),
            timeout=search_timeout,
        )
    except asyncio.TimeoutError:
        return [
            types.TextContent(
                type="text",
                text=_ensure_response(
                    {
                        "error": "Search timeout",
                        "details": "Search operation exceeded 10 second timeout",
                        "suggestion": "Try a simpler query or check index status with get_status",
                    }
                ),
            )
        ]
    except Exception as e:
        logger.error(f"Search failed: {type(e).__name__}")
        return [
            types.TextContent(
                type="text",
                text=_ensure_response(
                    {
                        "error": "Search failed",
                        "details": "The search service could not complete the request.",
                    }
                ),
            )
        ]
    finally:
        cancel.set()

    logger.info(f"Search completed with {len(result.results)} results")

    _indexing_active = indexing_thread is not None and indexing_thread.is_alive()
    semantic = result.semantic_requested
    source_type = result.source_type.value if result.source_type is not None else None
    friction_categories = list(result.friction_categories)
    history_labels = list(result.history_labels)
    history_repos = list(result.history_repos)
    include_source_metadata = result.include_source_metadata
    readiness = result.readiness
    # Served from the published generation while a live rebuild indexes a
    # newer commit: label it with the stale readiness (#145).
    stale_readiness = (
        readiness
        if isinstance(readiness, dict) and readiness.get("state") == "stale_commit"
        else None
    )
    coverage = getattr(result, "coverage", None)
    if not (isinstance(coverage, dict) and coverage.get("state") == "degraded"):
        coverage = None
    semantic_readiness = result.semantic_readiness

    def search_response_text(payload: Any) -> list[types.TextContent]:
        # The legacy DEBUG path prints a response excerpt. Role evidence and
        # the query must never enter diagnostics.
        if options.role is not None:
            return [types.TextContent(type="text", text=json.dumps(payload, indent=2))]
        return _json_text_response(payload)

    if result.index_unavailable is not None:
        return search_response_text(
            {
                "error": "Index unavailable",
                "code": result.index_unavailable.code,
                "tool": "search_code",
                "safe_fallback": result.index_unavailable.safe_fallback,
                "readiness": result.index_unavailable.readiness,
                "message": result.index_unavailable.message,
                "remediation": result.index_unavailable.remediation,
                "query": query,
            }
        )
    if result.code in SEARCH_ERROR_LABELS:
        return search_response_text(
            {
                "error": SEARCH_ERROR_LABELS[result.code],
                "code": result.code,
                "message": result.message,
            }
        )
    rerank = getattr(result, "rerank", None) if options.role is not None else None
    if result.code == "semantic_not_ready":
        return search_response_text(
            {
                "results": [],
                "code": "semantic_not_ready",
                "query": query,
                "semantic_requested": True,
                **({"rerank": rerank} if rerank is not None else {}),
                "semantic_source": "semantic",
                "semantic_profile_id": result.semantic_profile_id,
                "semantic_collection_name": result.semantic_collection_name,
                "semantic_fallback_status": "refused_not_ready",
                "semantic_readiness": semantic_readiness,
                "message": result.message,
                "remediation": (
                    semantic_readiness.get("remediation") if semantic_readiness else None
                ),
            }
        )
    if result.code == "semantic_search_failed":
        details = getattr(result, "details", None)
        return search_response_text(
            {
                "results": [],
                "code": "semantic_search_failed",
                "query": query,
                "semantic_requested": True,
                **({"rerank": rerank} if rerank is not None else {}),
                "semantic_source": "semantic",
                "semantic_profile_id": result.semantic_profile_id,
                "semantic_collection_name": result.semantic_collection_name,
                "semantic_fallback_status": "failed_runtime",
                "semantic_readiness": semantic_readiness,
                "message": result.message,
                **({"details": details} if details else {}),
            }
        )

    registered_path = readiness.get("registered_path") if isinstance(readiness, dict) else None
    matches = [item for item in result.results if _may_show_hit(item.file, registered_path)]
    hidden = len(result.results) - len(matches)
    if hidden and rerank is not None:
        rerank = {**rerank, "returned_count": len(matches)}
    if matches:
        results_data = []
        for item in matches:
            file_path = _translate_path(item.file, registered_path)
            line = item.line
            result_item = {
                "file": file_path,
                "line": line,
                "line_end": item.line_end,
                "symbol": item.symbol,
                "snippet": item.snippet,
                "last_indexed": item.last_indexed,
            }
            if item.source_metadata is not None:
                result_item["source_metadata"] = item.source_metadata
            if semantic:
                if item.language:
                    result_item["language"] = item.language
                result_item["semantic_source"] = item.semantic_source
                result_item["semantic_profile_id"] = item.semantic_profile_id
                result_item["semantic_collection_name"] = item.semantic_collection_name
            if line and file_path:
                offset = line - 1
                result_item["_usage_hint"] = (
                    f"For more context: Read(file_path='{file_path}', offset={offset}, limit=30)"
                )
            results_data.append(result_item)

        # Lazy summarization enqueue. Skipped while a staged rebuild runs: the
        # summaries would land in the generation it is about to replace (#145).
        rebuilding = isinstance(readiness, dict) and bool(readiness.get("rebuild"))
        if lazy_ctx is not None:
            lazy_allowed = (
                isinstance(readiness, dict)
                and readiness.get("repository_id") == lazy_ctx.repo_id
                and Path(lazy_ctx.sqlite_store.db_path).resolve()
                == Path(lazy_summarizer.db_path).resolve()
                and repo_resolver.accepts_writes(lazy_ctx)
            )
            lazy_fence = repo_resolver.write_fence(lazy_ctx)
        else:
            lazy_allowed, lazy_fence = _lazy_write_fence(repo_resolver, readiness)
        if (
            lazy_summarizer
            and lazy_summarizer.can_summarize()
            and sqlite_store
            and not rebuilding
            and lazy_allowed
        ):
            # CHUNKERSAFE Lane A: find_chunk_at_line is a scheme-dependent
            # code_chunks read; fail closed and skip summarization over an
            # incompatible/rebuilding index rather than enqueue stale-scheme rows.
            scheme_readable = True
            try:
                scheme_status, _sc_marker, _sc_target = sqlite_store.get_chunk_scheme_status()
                scheme_readable = scheme_status in (
                    "compatible",
                    "compatible_legacy",
                    "empty",
                )
            except Exception:
                scheme_readable = False
            if scheme_readable:
                enqueued = set()
                for item in matches[:5]:
                    raw_file = item.file
                    raw_line = item.line or 1
                    if raw_file and raw_line:
                        chunk_info = sqlite_store.find_chunk_at_line(raw_file, int(raw_line))
                        if chunk_info:
                            identity = chunk_info.get("chunk_hash")
                            if identity and identity in enqueued:
                                continue
                            enqueued.add(identity)
                            if lazy_fence is None:
                                lazy_summarizer.enqueue(chunk_info)
                            else:
                                lazy_summarizer.enqueue(chunk_info, write_fence=lazy_fence)

        filtered_or_enriched = bool(
            source_type
            or friction_categories
            or history_labels
            or history_repos
            or include_source_metadata
        )
        search_response: dict[str, Any] | list[dict[str, Any]]
        if semantic or filtered_or_enriched or rerank is not None:
            search_response = {
                "results": results_data,
                "query": query,
            }
            if rerank is not None:
                search_response["rerank"] = rerank
            if semantic:
                search_response["semantic_requested"] = True
                search_response["semantic_source"] = result.semantic_source
                search_response["semantic_profile_id"] = result.semantic_profile_id
                search_response["semantic_collection_name"] = result.semantic_collection_name
                search_response["semantic_fallback_status"] = result.semantic_fallback_status
            if source_type:
                search_response["source_type"] = source_type
            if friction_categories:
                search_response["friction_categories"] = friction_categories
            if history_labels:
                search_response["history_labels"] = history_labels
            if history_repos:
                search_response["history_repos"] = history_repos
            if include_source_metadata:
                search_response["include_source_metadata"] = True
            if _indexing_active:
                search_response["indexing_in_progress"] = True
                search_response["note"] = (
                    "Initial index is still building — results may be incomplete"
                )
        elif _indexing_active:
            search_response = {
                "results": results_data,
                "indexing_in_progress": True,
                "note": "Initial index is still building — results may be incomplete",
            }
        elif coverage is not None or stale_readiness is not None:
            # Like indexing-in-progress, degraded coverage or stale results
            # switch the bare list to the envelope so the caller sees what is
            # missing or how old the results are (#117, #145).
            search_response = {"results": results_data, "query": query}
        else:
            search_response = results_data
        if stale_readiness is not None and isinstance(search_response, dict):
            search_response["readiness"] = stale_readiness
            note = _stale_note(stale_readiness)
            search_response["note"] = (
                f"{search_response['note']}; {note}" if search_response.get("note") else note
            )
        if coverage is not None and isinstance(search_response, dict):
            _add_coverage(search_response, coverage)
        return search_response_text(search_response)
    else:
        response_data: dict = {
            "results": [],
            "query": query,
            "message": (
                "No results yet — initial index is still building"
                if _indexing_active
                else result.message or nothing_found("No results found in index")
            ),
        }
        if rerank is not None:
            response_data["rerank"] = rerank
        if semantic:
            response_data["semantic_requested"] = True
            response_data["semantic_source"] = result.semantic_source
            response_data["semantic_profile_id"] = result.semantic_profile_id
            response_data["semantic_collection_name"] = result.semantic_collection_name
            response_data["semantic_fallback_status"] = result.semantic_fallback_status
        if source_type:
            response_data["source_type"] = source_type
        if friction_categories:
            response_data["friction_categories"] = friction_categories
        if history_labels:
            response_data["history_labels"] = history_labels
        if history_repos:
            response_data["history_repos"] = history_repos
        if include_source_metadata:
            response_data["include_source_metadata"] = True
        if readiness is not None:
            response_data["readiness"] = (
                readiness if isinstance(readiness, dict) else readiness.to_dict()
            )
        if _indexing_active:
            response_data["indexing_in_progress"] = True
        if stale_readiness is not None:
            response_data["note"] = _stale_note(stale_readiness)
        if coverage is not None:
            _add_coverage(response_data, coverage)
        return search_response_text(response_data)


def _build_repositories(repo_resolver: Any, dispatcher: Any = None) -> list:
    """Return a list of health rows for all registered repositories."""
    from mcp_server.health.repo_status import build_health_row

    if repo_resolver is None:
        return []
    registry = getattr(repo_resolver, "_registry", None)
    if registry is None:
        return []
    try:
        all_repos = registry.get_all_repositories()
    except Exception:
        return []
    rows = []
    for info in all_repos.values():
        features = None
        semantic_readiness = None
        if dispatcher is not None and hasattr(dispatcher, "get_runtime_feature_status"):
            try:
                readiness = _classify_ctx(repo_resolver, str(info.path))
                if readiness is not None and readiness.ready:
                    ctx = (
                        repo_resolver.resolve_ready(info.path)
                        if isinstance(repo_resolver, RepoResolver)
                        else repo_resolver.resolve(info.path)
                    )
                    if ctx is not None:
                        features = dispatcher.get_runtime_feature_status(ctx)
                        semantic_readiness = ReadinessClassifier.classify_semantic_registered(
                            ctx.registry_entry,
                            ctx.sqlite_store,
                        )
            except Exception:
                features = None
        rows.append(
            build_health_row(
                info,
                features=features,
                semantic_readiness=semantic_readiness,
                registry=registry,
            )
        )
    return rows


async def handle_get_status(
    *,
    arguments: dict,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver,
    sqlite_store: Any = None,
    file_watcher: Any = None,
    indexing_thread: Any = None,
    indexing_started_at: Optional[float] = None,
    indexing_total_files: int = 0,
    lazy_summarizer: Any = None,
    server_version: str = "unknown",
    use_simple_dispatcher: bool = False,
    current_session: Any = None,
    client_name: Optional[str] = None,
) -> Sequence[types.TextContent]:
    from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
    from mcp_server.indexing.summarization import _provider_key
    from mcp_server.plugins.plugin_factory import PluginFactory

    ctx = _resolve_ctx(repo_resolver, None)

    try:
        if ctx is not None and hasattr(dispatcher, "get_statistics"):
            stats = dispatcher.get_statistics(ctx)  # type: ignore[call-arg]
            health = dispatcher.health_check(ctx) if hasattr(dispatcher, "health_check") else {}  # type: ignore[call-arg]
        elif hasattr(dispatcher, "get_statistics"):
            stats = dispatcher.get_statistics()  # type: ignore[call-arg]
            health = dispatcher.health_check() if hasattr(dispatcher, "health_check") else {}  # type: ignore[call-arg]
        else:
            plugin_count = len(dispatcher.plugins()) if hasattr(dispatcher, "plugins") else 0
            stats = {
                "total_plugins": plugin_count,
                "loaded_languages": [],
                "supported_languages": plugin_count,
                "operations": {},
                "by_language": {},
            }
            health = {"status": "unknown"}
    except TypeError:
        stats = {
            "total_plugins": 0,
            "loaded_languages": [],
            "supported_languages": 0,
            "operations": {},
            "by_language": {},
        }
        health = {"status": "unknown"}

    _is_enhanced = isinstance(dispatcher, EnhancedDispatcher)
    _indexing_alive = indexing_thread is not None and indexing_thread.is_alive()
    features: dict = {
        "timeout_protection": True,
        "file_watcher": file_watcher is not None,
        "initial_index_running": _indexing_alive,
        "indexing_elapsed_seconds": (
            int(time.time() - indexing_started_at)
            if (_indexing_alive and indexing_started_at)
            else None
        ),
        "indexing_estimated_files": (
            indexing_total_files if (_indexing_alive and indexing_total_files) else None
        ),
    }
    if _is_enhanced:
        semantic_configured = bool(getattr(dispatcher, "_semantic_enabled", False))
        semantic_active = False
        if ctx is not None and hasattr(dispatcher, "get_runtime_feature_status"):
            try:
                runtime_features = dispatcher.get_runtime_feature_status(ctx)  # type: ignore[call-arg]
                semantic_active = runtime_features.get("semantic", {}).get("status") == "available"
            except Exception:
                semantic_active = False
        features.update(
            {
                "dynamic_loading": getattr(dispatcher, "_use_factory", False),
                "lazy_loading": getattr(dispatcher, "_lazy_load", False),
                "advanced_features": getattr(dispatcher, "_enable_advanced", False),
                "semantic_search_configured": semantic_configured,
                "semantic_search_enabled": semantic_active,
                "semantic_indexer_active": semantic_active,
            }
        )

    repositories = _build_repositories(repo_resolver, dispatcher)
    status_data = {
        "status": health.get("status", "operational"),
        "version": server_version,
        "dispatcher_type": dispatcher.__class__.__name__,
        "dispatcher_mode": "simple" if use_simple_dispatcher else "enhanced",
        "features": features,
        "languages": {
            "supported": stats.get("supported_languages", 0),
            "loaded": len(stats.get("loaded_languages", [])),
            "loaded_list": stats.get("loaded_languages", []),
        },
        "plugins": {
            "total": stats.get("total_plugins", 0),
            "by_language": stats.get("by_language", {}),
        },
        "operations": stats.get("operations", {}),
        "health": health,
        "summarization": {
            "available": lazy_summarizer.can_summarize() if lazy_summarizer else False,
            "mcp_sampling": (
                lazy_summarizer._has_sampling_capability() if lazy_summarizer else False
            ),
            "direct_api": lazy_summarizer._has_direct_api() if lazy_summarizer else False,
            "api_provider": (
                "anthropic"
                if _provider_key("ANTHROPIC_API_KEY")
                else "openai" if _provider_key("OPENAI_API_KEY") else None
            ),
            "client": client_name,
            "session_available": current_session is not None,
        },
        "repositories": repositories,
        "grammars": _grammar_status(
            [
                str(row.get("repo_id"))
                for row in repositories
                if isinstance(row, dict) and _lacks_languages(row.get("coverage"))
            ]
        ),
    }
    availability_rows = PluginFactory.get_plugin_availability()
    counts: dict[str, int] = {}
    for row in availability_rows:
        state = row.get("state", "load_error")
        counts[state] = counts.get(state, 0) + 1
    status_data["plugins"]["availability_counts"] = counts
    return [types.TextContent(type="text", text=_ensure_response(status_data))]


def _lacks_languages(coverage: Any) -> bool:
    """Degraded for a missing grammar, not only for files that cannot be parsed."""
    return (
        isinstance(coverage, dict)
        and coverage.get("state") == "degraded"
        and bool(coverage.get("unavailable_languages") or not coverage.get("incomplete_file_count"))
    )


def _grammar_status(repositories_degraded: Optional[list] = None) -> dict:
    """Tree-sitter grammar availability (#116 review S3).

    ``state`` is ``grammar_unavailable`` when a registry grammar is missing
    from the local cache and libs dir, or ``libs_dir_unsafe`` when every
    grammar loads but the libs dir fails its checks. ``repositories_degraded``
    lists repositories whose published generation left languages out (#117).
    """
    try:
        from mcp_server.utils import grammar_cache

        return grammar_cache.grammar_status(repositories_degraded=repositories_degraded)
    except Exception:  # noqa: BLE001 - status must not fail
        return {
            "state": "grammar_unavailable",
            "ready": False,
            "missing_grammars": [],
            "languages": [],
            "repositories_degraded": sorted(repositories_degraded or []),
            "error": "Tree-sitter grammar availability check failed.",
            "remediation": "Run `mcp-index grammars check` for details.",
        }


async def handle_list_plugins(
    *,
    arguments: dict,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver,
    plugin_manager: Any = None,
) -> Sequence[types.TextContent]:
    from mcp_server.plugins.plugin_factory import PluginFactory

    availability_rows = PluginFactory.get_plugin_availability()
    counts: dict[str, int] = {}
    for row in availability_rows:
        state = row.get("state", "load_error")
        counts[state] = counts.get(state, 0) + 1

    response_data: dict = {
        "plugin_manager_plugins": [],
        "supported_languages": [],
        "loaded_plugins": [],
        "plugin_availability": availability_rows,
        "availability_counts": counts,
    }

    if plugin_manager is not None:
        plugin_infos = plugin_manager._registry.list_plugins()
        plugin_status = plugin_manager.get_plugin_status()
        for info in plugin_infos:
            status = plugin_status.get(info.name, {})
            response_data["plugin_manager_plugins"].append(
                {
                    "name": info.name,
                    "version": info.version,
                    "description": info.description,
                    "language": info.language,
                    "file_extensions": info.file_extensions,
                    "state": status.get("state", "unknown"),
                    "enabled": status.get("enabled", False),
                }
            )

    if hasattr(dispatcher, "supported_languages"):
        try:
            response_data["supported_languages"] = dispatcher.supported_languages()  # type: ignore[call-arg]
        except TypeError:
            response_data["supported_languages"] = dispatcher.supported_languages  # type: ignore[assignment]

    if hasattr(dispatcher, "_by_lang"):
        for lang, plugin in dispatcher._by_lang.items():  # type: ignore[attr-defined]
            loaded = {
                "language": lang,
                "class": plugin.__class__.__name__,
                "is_generic": "GenericTreeSitterPlugin" in plugin.__class__.__name__,
                "semantic_enabled": getattr(plugin, "_enable_semantic", False),
            }
            if hasattr(plugin, "get_indexed_count"):
                loaded["indexed_files"] = plugin.get_indexed_count()
            response_data["loaded_plugins"].append(loaded)

    return [types.TextContent(type="text", text=_ensure_response(response_data))]


def _scoped_reindex_failure(sync_result: IndexSyncResult) -> list[types.TextContent]:
    kept = kept_index_note(sync_result)
    return _json_text_response(
        {
            "error": "Reindex failed",
            "code": "reindex_failed",
            "details": (
                f"The scoped update failed. {kept}"
                if kept
                else "The scoped update failed and the index requires a full rebuild."
            ),
            **reindex_failure_effect(),
        }
    )


def _staged_rebuild_failure(sync_result: IndexSyncResult) -> list[types.TextContent]:
    if sync_result.code == INDEXING_DISABLED:
        return _json_text_response(
            {
                "error": "Reindex failed",
                "code": INDEXING_DISABLED,
                "message": sync_result.error,
                "mutation_performed": False,
            }
        )
    only_semantic = (
        getattr(sync_result, "previous_generation_serving", False) is True
        and getattr(sync_result, "semantic_incomplete", None) is not None
    )
    kept = kept_index_note(sync_result)
    if kept is None and sync_result.failure_recorded:
        kept = NO_INDEX_IN_SERVICE
    return _json_text_response(
        {
            "error": "Reindex failed",
            "code": sync_result.code or "reindex_failed",
            # The cause is the redacted text that `repository sync` prints.
            "details": (
                "Only semantic work failed, so this update was not published. "
                "The previous index stays in service. "
                f"Cause: {sync_result.semantic_incomplete['error']}"
                if only_semantic
                else "The staged repository rebuild did not publish an index."
                + (f" {kept}" if kept else "")
            ),
            "readiness": sync_result.readiness,
            **staged_reindex_failure_effect(sync_result),
        }
    )


def _file_reindex_failure(target: Path, requested_path: str | None) -> list[types.TextContent]:
    return _json_text_response(
        {
            "error": "Reindex failed",
            "code": "reindex_failed",
            "path": str(target),
            "message": f"Error reindexing {requested_path}",
            "details": "The index could not be updated for this file.",
            "mutation_performed": False,
        }
    )


def _tool_execution_failure(name: str) -> list[types.TextContent]:
    return _json_text_response(
        {
            "error": f"Tool execution failed: {name}",
            "details": "The server could not complete the tool call.",
            "tool": name,
        }
    )


async def handle_reindex(
    *,
    arguments: dict,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver,
    sqlite_store: Any = None,
    request_experimental: Any = None,
    task_registry: Any = None,
    git_index_manager: Optional["GitAwareIndexManager"] = None,
) -> Sequence[types.TextContent] | types.CreateTaskResult:
    if isinstance(dispatcher, SimpleDispatcher):
        # It only reads, so a build could only fail.
        return _json_text_response(
            {
                "error": "Reindex failed",
                "code": "reindex_unsupported",
                "message": REINDEX_UNSUPPORTED,
                "mutation_performed": False,
            }
        )
    path = (arguments or {}).get("path")
    repository = (arguments or {}).get("repository")
    repository_readiness = _classify_ctx(repo_resolver, repository) if repository else None

    # Sandbox check for repository when it looks like a path
    repository_path = _repository_selector_path(repository, repository_readiness)
    if repository_path is not None:
        allowed = _allowed_roots()
        if not _path_within_allowed(repository_path, allowed):
            return [
                types.TextContent(
                    type="text",
                    text=_ensure_response(
                        {
                            "error": "Path outside allowed roots",
                            "code": "path_outside_allowed_roots",
                            "path": str(repository_path.resolve()),
                            "allowed_roots": [str(r) for r in allowed],
                            "hint": "Set MCP_ALLOWED_ROOTS using the OS path separator to expand the allowlist.",
                        }
                    ),
                )
            ]

    # Conflict detection: both path and repository provided but resolve to different repos
    if path and repository:
        readiness_from_path = _classify_ctx(repo_resolver, str(path))
        readiness_from_repo = repository_readiness
        if (
            readiness_from_path is not None
            and readiness_from_repo is not None
            and readiness_from_path.repository_id is not None
            and readiness_from_repo.repository_id is not None
            and readiness_from_path.repository_id != readiness_from_repo.repository_id
        ):
            return _json_text_response(
                {
                    "error": "Conflicting scope",
                    "code": "conflicting_path_and_repository",
                    "path": str(path),
                    "repository": repository,
                    "hint": "Provide only one, or ensure both resolve to the same repo.",
                }
            )

    scope_arg = repository or (str(path) if path else None)
    readiness = repository_readiness if repository else _classify_ctx(repo_resolver, scope_arg)
    alias_bypasses_sandbox = path is None and _is_exact_registered_selector(readiness)
    if readiness is not None and not readiness.ready:
        if readiness.state not in _RECOVERABLE_REINDEX_STATES:
            return _secondary_readiness_refusal_response(readiness, "reindex")

        registered_path = (
            Path(readiness.registered_path).expanduser() if readiness.registered_path else None
        )
        recovery_target = Path(path).expanduser() if path else registered_path
        allowed = _allowed_roots()
        whole_repository = (
            registered_path is not None
            and recovery_target is not None
            and recovery_target.resolve(strict=False) == registered_path.resolve(strict=False)
            and not recovery_target.is_file()
        )
        if recovery_target is None or not recovery_target.exists():
            return _json_text_response(
                {"error": "Path not found", "path": str(recovery_target or scope_arg)}
            )
        if not alias_bypasses_sandbox and not _path_within_allowed(recovery_target, allowed):
            return _json_text_response(
                {
                    "error": "Path outside allowed roots",
                    "code": "path_outside_allowed_roots",
                    "path": str(recovery_target.resolve()),
                    "allowed_roots": [str(root) for root in allowed],
                    "hint": "Set MCP_ALLOWED_ROOTS using the OS path separator to expand the allowlist.",
                }
            )
        if git_index_manager is None or not whole_repository or readiness.repository_id is None:
            return _json_text_response(
                {
                    "error": "Full repository rebuild required",
                    "code": "full_rebuild_required",
                    "readiness": readiness.to_dict(),
                    "mutation_performed": False,
                    "hint": "Reindex the registered repository without a file or nested path scope.",
                }
            )
        if request_experimental is not None and request_experimental.is_task:
            return _json_text_response(
                {
                    "error": "Whole-repository rebuild does not support task mode",
                    "code": "task_scope_unsupported",
                    "mutation_performed": False,
                    "hint": "Retry without a task object for a synchronous staged rebuild.",
                }
            )
        sync_result = await anyio.to_thread.run_sync(
            git_index_manager.rebuild_repository_index,
            readiness.repository_id,
            abandon_on_cancel=False,
        )
        if sync_result.action != "full_index":
            return _staged_rebuild_failure(sync_result)
        return _json_text_response(
            {
                "path": str(recovery_target),
                "mode": "staged_full",
                "indexed_files": sync_result.files_processed,
                "mutation_performed": True,
                "commit": sync_result.commit,
                "recovery": sync_result.readiness,
                "semantic": sync_result.semantic,
            }
        )

    # Resolve ctx — repository takes precedence when both are set and consistent
    ctx = _resolve_ctx(repo_resolver, scope_arg)
    if ctx is None and isinstance(repo_resolver, RepoResolver):
        return _resolution_transition_response("reindex")
    active_store = ctx.sqlite_store if ctx is not None else sqlite_store

    allowed = _allowed_roots()
    # Determine target_path: prefer ctx.workspace_root when ctx resolved, else path
    if path:
        target_path = Path(path).expanduser()
        if ctx is not None and not target_path.is_absolute():
            target_path = ctx.workspace_root / target_path
    elif ctx is not None:
        target_path = ctx.workspace_root
    else:
        target_path = allowed[0]

    if not target_path.exists():
        return _json_text_response({"error": "Path not found", "path": str(target_path)})

    target_path = target_path.resolve(strict=True)

    if not alias_bypasses_sandbox and not _path_within_allowed(target_path, allowed):
        return _json_text_response(
            {
                "error": "Path outside allowed roots",
                "code": "path_outside_allowed_roots",
                "path": str(target_path.resolve()),
                "allowed_roots": [str(r) for r in allowed],
                "hint": "Set MCP_ALLOWED_ROOTS using the OS path separator to expand the allowlist.",
            }
        )

    if ctx is not None:
        workspace_root = ctx.workspace_root.expanduser().resolve(strict=True)
        try:
            target_path.relative_to(workspace_root)
        except ValueError:
            return _json_text_response(
                {
                    "error": "Reindex path is outside the selected repository",
                    "code": "path_outside_selected_repository",
                    "repository_id": ctx.repo_id,
                    "path": str(target_path),
                    "mutation_performed": False,
                }
            )

    whole_repository = (
        ctx is not None
        and target_path.resolve(strict=False) == ctx.workspace_root.resolve(strict=False)
        and not target_path.is_file()
    )
    if git_index_manager is not None and whole_repository and ctx is not None:
        if request_experimental is not None and request_experimental.is_task:
            return _json_text_response(
                {
                    "error": "Whole-repository rebuild does not support task mode",
                    "code": "task_scope_unsupported",
                    "mutation_performed": False,
                    "hint": "Retry without a task object for a synchronous staged rebuild.",
                }
            )
        sync_result = await anyio.to_thread.run_sync(
            git_index_manager.rebuild_repository_index, ctx.repo_id, abandon_on_cancel=False
        )
        if sync_result.action != "full_index":
            return _staged_rebuild_failure(sync_result)
        return _json_text_response(
            {
                "path": str(target_path),
                "mode": "staged_full",
                "indexed_files": sync_result.files_processed,
                "mutation_performed": True,
                "commit": sync_result.commit,
                "recovery": sync_result.readiness,
                "semantic": sync_result.semantic,
            }
        )

    if path and target_path.is_file():
        if request_experimental is not None and request_experimental.is_task:
            return await request_experimental.run_task(
                lambda task: run_reindex_task(
                    task=task,
                    registry=task_registry,
                    dispatcher=dispatcher,
                    ctx=ctx,
                    active_store=active_store,
                    target_path=target_path,
                    requested_path=path,
                    repo_resolver=repo_resolver,
                ),
                model_immediate_response="Reindex task created; poll tasks/get or tasks/result for progress.",
            )
        try:
            durable_files = 0
            indexed_files = 0

            def index_file(current):
                nonlocal durable_files, indexed_files
                if current is None:
                    result = dispatcher.index_file(target_path)
                    indexed_files = _file_mutation_count(result)
                    return result
                result = dispatcher.index_file(current, target_path)
                indexed_files = _file_mutation_count(result)
                durable_files = _record_reindexed_files(
                    current.sqlite_store, ctx.workspace_root, target_path
                )
                return result

            await anyio.to_thread.run_sync(
                run_repository_mutation, repo_resolver, ctx, index_file, abandon_on_cancel=False
            )
            mutation_performed = bool(indexed_files) or isinstance(repo_resolver, RepoResolver)
            file_response = {
                "path": str(target_path),
                "mode": "file",
                "indexed_files": indexed_files,
                "durable_files": durable_files,
                "mutation_performed": mutation_performed,
                "message": (
                    f"Reindexed file: {path}"
                    if indexed_files
                    else (
                        "File unchanged; index generation refreshed"
                        if mutation_performed
                        else "File unchanged"
                    )
                ),
            }
        except RepositoryMutationNeedsRebuild as exc:
            return _scoped_reindex_failure(exc.sync)
        except (RepositoryMutationDisabled, RepositoryMutationOwnerChanged) as exc:
            return _staged_rebuild_failure(exc.sync)
        except Exception:
            return _file_reindex_failure(target_path, path)
        _add_unparsed(file_response, repo_resolver, ctx, target_path)
        return _json_text_response(file_response)
    else:
        if request_experimental is not None and request_experimental.is_task:
            return await request_experimental.run_task(
                lambda task: run_reindex_task(
                    task=task,
                    registry=task_registry,
                    dispatcher=dispatcher,
                    ctx=ctx,
                    active_store=active_store,
                    target_path=target_path,
                    requested_path=path,
                    repo_resolver=repo_resolver,
                ),
                model_immediate_response="Reindex task created; poll tasks/get or tasks/result for progress.",
            )

        def index_directory(current):
            if current is None:
                stats = dispatcher.index_directory(target_path, recursive=True)
                store = active_store
            else:
                stats = dispatcher.index_directory(current, target_path, recursive=True)
                store = current.sqlite_store
            stats["durable_files"] = (
                _record_reindexed_files(store, ctx.workspace_root, target_path)
                if current is not None and store is not None
                else 0
            )
            stats["lexical_rows"] = store.rebuild_fts_code() if store else 0
            return stats

        try:
            stats = await anyio.to_thread.run_sync(
                run_repository_mutation,
                repo_resolver,
                ctx,
                index_directory,
                abandon_on_cancel=False,
            )
        except RepositoryMutationNeedsRebuild as exc:
            return _scoped_reindex_failure(exc.sync)
        except (RepositoryMutationDisabled, RepositoryMutationOwnerChanged) as exc:
            return _staged_rebuild_failure(exc.sync)
        durable_files = stats["durable_files"]
        lexical_rows = stats["lexical_rows"]

        response_data = {
            "path": str(target_path),
            "mode": "merge",
            "mutation_performed": True,
            "indexed_files": stats.get("indexed_files"),
            "ignored_files": stats.get("ignored_files"),
            "failed_files": stats.get("failed_files"),
            "total_files": stats.get("total_files"),
            "by_language": stats.get("by_language"),
            "lexical_rows": lexical_rows,
            "durable_files": durable_files,
            "semantic_indexed": stats.get("semantic_indexed"),
            "semantic_failed": stats.get("semantic_failed"),
            "semantic_skipped": stats.get("semantic_skipped"),
            "semantic_blocked": stats.get("semantic_blocked"),
            "semantic_stage": stats.get("semantic_stage"),
            "summaries_written": stats.get("summaries_written"),
            "summary_chunks_attempted": stats.get("summary_chunks_attempted"),
            "summary_missing_chunks": stats.get("summary_missing_chunks"),
            "total_embedding_units": stats.get("total_embedding_units"),
            "semantic_error": "Semantic indexing failed." if stats.get("semantic_error") else None,
            "semantic_blocker": stats.get("semantic_blocker"),
            "semantic_paths_queued": stats.get("semantic_paths_queued"),
            "semantic_indexer_present": stats.get("semantic_indexer_present"),
            "merge_note": (
                "Changed/new files updated; deleted files are not purged — "
                "FileWatcher handles those on next change, or reindex again after deletions."
            ),
        }
        _add_unparsed(response_data, repo_resolver, ctx, target_path)
        return _json_text_response(response_data)


def _summary_unavailable(writer: Any) -> list[types.TextContent]:
    """Preserve the refusal contract and identify which prerequisite is absent."""
    from mcp_server.indexing.summarization import ChunkWriter

    details = (
        "This runtime did not initialize a summary writer. Check the server's summary support."
        if writer is None
        else "The summary writer has no available client sampling or direct provider configuration."
    )
    if isinstance(writer, ChunkWriter) and (refusal := writer.refusal()):
        details += " " + refusal
    return _json_text_response({"error": "Summarization not available", "details": details})


async def handle_write_summaries(
    *,
    arguments: dict,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver,
    sqlite_store: Any = None,
    lazy_summarizer: Any = None,
    current_session: Any = None,
    client_name: Optional[str] = None,
    request_experimental: Any = None,
    task_registry: Any = None,
) -> Sequence[types.TextContent] | types.CreateTaskResult:
    from mcp_server.config.settings import Settings
    from mcp_server.indexing.summarization import ComprehensiveChunkWriter, merge_committed_model

    repository = (arguments or {}).get("repository")
    readiness = _classify_ctx(repo_resolver, repository)
    repository_path = _repository_selector_path(repository, readiness)

    if repository_path is not None:
        allowed = _allowed_roots()
        if not _path_within_allowed(repository_path, allowed):
            return [
                types.TextContent(
                    type="text",
                    text=_ensure_response(
                        {
                            "error": "Path outside allowed roots",
                            "code": "path_outside_allowed_roots",
                            "path": str(repository_path.resolve()),
                            "allowed_roots": [str(r) for r in allowed],
                            "hint": "Set MCP_ALLOWED_ROOTS using the OS path separator to expand the allowlist.",
                        }
                    ),
                )
            ]

    if readiness is not None and not readiness.ready:
        return _secondary_readiness_refusal_response(readiness, "write_summaries")
    if readiness is not None and getattr(readiness, "rebuild", None):
        return _rebuild_in_progress_response("write_summaries", readiness)

    ctx = _resolve_ctx(repo_resolver, repository)
    if ctx is None and isinstance(repo_resolver, RepoResolver):
        return _resolution_transition_response("write_summaries")
    active_store = ctx.sqlite_store if ctx is not None else sqlite_store

    if lazy_summarizer is None or not lazy_summarizer.can_summarize():
        return _summary_unavailable(lazy_summarizer)

    if active_store is None:
        return [
            types.TextContent(
                type="text",
                text=_ensure_response(
                    {
                        "error": "sqlite_store not initialized",
                    }
                ),
            )
        ]

    db_path = active_store.db_path
    limit_arg = int((arguments or {}).get("limit", 500))
    model_used = None
    work = SummaryWork()

    # Recheck right before writing: a rebuild that started since admission
    # refuses now, and one that starts mid-run stops it at the next batch.
    if _write_blocked(repo_resolver, ctx):
        return _rebuild_in_progress_response(
            "write_summaries", _classify_ctx(repo_resolver, repository)
        )

    def write_blocked() -> bool:
        return _write_blocked(repo_resolver, ctx)

    # Checked at each write transaction, after the provider call returns: a
    # fenced batch stores nothing, and every committed batch precedes any
    # rebuild's snapshot because the fence holds the writer lock (#145).
    write_fence = _write_fence(repo_resolver, ctx)

    def classify_summary_readiness() -> dict[str, Any] | None:
        current = _classify_ctx(repo_resolver, repository)
        return current.to_dict() if current is not None else None

    if request_experimental is not None and request_experimental.is_task:
        return await request_experimental.run_task(
            lambda task: run_write_summaries_task(
                task=task,
                registry=task_registry,
                active_store=active_store,
                current_session=current_session,
                client_name=client_name,
                limit_arg=limit_arg,
                model_used=model_used,
                write_blocked=write_blocked,
                write_fence=write_fence,
                classify_readiness=classify_summary_readiness,
            ),
            model_immediate_response=(
                "Summary task created; use tasks/get and tasks/result to observe bounded progress."
            ),
        )

    _settings = Settings.from_environment()
    profile_id = _settings.get_semantic_default_profile()
    writer = ComprehensiveChunkWriter(
        db_path=db_path,
        qdrant_client=None,
        session=current_session,
        client_name=client_name,
        summarization_config={
            **_settings.get_profile_summarization_config(profile_id),
            "profile_id": profile_id,
        },
        write_fence=write_fence,
    )
    written = committed = attempted = missing = 0
    fenced = busy = False
    while written < limit_arg:
        summary_result = await writer.process_scope(
            limit=min(SUMMARY_PASS_LIMIT, limit_arg - written),
            max_batches=1,
            cancel_check=write_blocked,
        )
        work.add(getattr(summary_result, "work", SummaryWork()))
        model_used = merge_committed_model(model_used, committed, summary_result)
        written += summary_result.summaries_written
        committed += int(getattr(summary_result, "summaries_committed", 0) or 0)
        attempted += summary_result.chunks_attempted
        missing += len(summary_result.missing_chunk_ids)
        fenced = bool(getattr(summary_result, "write_fenced", False))
        busy = bool(getattr(summary_result, "write_busy", False))
        if fenced or busy or getattr(summary_result, "cancelled", False):
            break
        if (
            summary_result.missing_chunk_ids
            or summary_result.summaries_written == 0
            or summary_result.remaining_chunks == 0
        ):
            break
    partial = dict(
        committed=committed,
        chunks_summarized=committed,
        limit=limit_arg,
        model_used=model_used,
        summary_chunks_attempted=attempted,
        summary_missing_chunks=missing,
        summary_work=work.to_dict(),
    )
    if fenced or write_blocked():
        return _rebuild_in_progress_response(
            "write_summaries", _classify_ctx(repo_resolver, repository), **partial
        )
    if busy:
        return _writer_busy_response(
            "write_summaries", _classify_ctx(repo_resolver, repository), **partial
        )

    return [
        types.TextContent(
            type="text",
            text=_ensure_response(
                {
                    "chunks_summarized": written,
                    "limit": limit_arg,
                    "model_used": model_used,
                    # Legacy sync flag indicates the requested mode, including zero work.
                    "persisted": True,
                    "summary_work": work.to_dict(),
                    "semantic_vectors_written": False,
                    "summary_chunks_attempted": attempted,
                    "summary_missing_chunks": missing,
                }
            ),
        )
    ]


async def handle_summarize_sample(
    *,
    arguments: dict,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver,
    sqlite_store: Any = None,
    lazy_summarizer: Any = None,
    current_session: Any = None,
    client_name: Optional[str] = None,
) -> Sequence[types.TextContent]:
    import sqlite3 as _sqlite3

    from mcp_server.config.settings import Settings
    from mcp_server.indexing.summarization import FileBatchSummarizer
    from mcp_server.storage.sqlite_store import assert_chunk_scheme_readable

    repository = (arguments or {}).get("repository")
    paths_arg = (arguments or {}).get("paths")
    repository_readiness = (
        _classify_ctx(repo_resolver, repository) if repository or not paths_arg else None
    )
    repository_path = _repository_selector_path(repository, repository_readiness)

    if repository_path is not None:
        allowed = _allowed_roots()
        if not _path_within_allowed(repository_path, allowed):
            return [
                types.TextContent(
                    type="text",
                    text=_ensure_response(
                        {
                            "error": "Path outside allowed roots",
                            "code": "path_outside_allowed_roots",
                            "path": str(repository_path.resolve()),
                            "allowed_roots": [str(r) for r in allowed],
                            "hint": "Set MCP_ALLOWED_ROOTS using the OS path separator to expand the allowlist.",
                        }
                    ),
                )
            ]

    n_arg = int((arguments or {}).get("n", 3))
    persist_flag = bool((arguments or {}).get("persist", False))

    if paths_arg:
        allowed = _allowed_roots()
        path_readiness_by_repo: dict[str, RepositoryReadiness] = {}
        for p in paths_arg:
            if _looks_like_path(p) and not _path_within_allowed(Path(p), allowed):
                return [
                    types.TextContent(
                        type="text",
                        text=_ensure_response(
                            {
                                "error": "Path outside allowed roots",
                                "code": "path_outside_allowed_roots",
                                "path": str(Path(p).resolve()),
                                "allowed_roots": [str(r) for r in allowed],
                                "hint": "Set MCP_ALLOWED_ROOTS using the OS path separator to expand the allowlist.",
                            }
                        ),
                    )
                ]
            path_readiness = _classify_ctx(repo_resolver, str(p))
            if path_readiness is not None:
                if (
                    repository_readiness is not None
                    and repository_readiness.repository_id != path_readiness.repository_id
                ):
                    return [
                        types.TextContent(
                            type="text",
                            text=_ensure_response(
                                {
                                    "error": "Conflicting scope",
                                    "code": "conflicting_path_and_repository",
                                    "path": str(p),
                                    "repository": repository,
                                    "hint": "Provide only one, or ensure both resolve to the same repo.",
                                }
                            ),
                        )
                    ]
                if not path_readiness.ready:
                    return _secondary_readiness_refusal_response(path_readiness, "summarize_sample")
                if persist_flag and getattr(path_readiness, "rebuild", None):
                    return _rebuild_in_progress_response("summarize_sample", path_readiness)
                repo_key = path_readiness.repository_id or ""
                path_readiness_by_repo[repo_key] = path_readiness

        if len(path_readiness_by_repo) > 1:
            return [
                types.TextContent(
                    type="text",
                    text=_ensure_response(
                        {
                            "error": "Conflicting scope",
                            "code": "conflicting_path_and_repository",
                            "paths": list(paths_arg),
                            "hint": "All explicit paths must resolve to one ready repository.",
                        }
                    ),
                )
            ]

    if repository_readiness is not None and not repository_readiness.ready:
        return _secondary_readiness_refusal_response(repository_readiness, "summarize_sample")
    if (
        persist_flag
        and repository_readiness is not None
        and getattr(repository_readiness, "rebuild", None)
    ):
        return _rebuild_in_progress_response("summarize_sample", repository_readiness)

    scope_arg = repository
    if not scope_arg and paths_arg:
        scope_arg = str(paths_arg[0])

    ctx = _resolve_ctx(repo_resolver, scope_arg)
    if ctx is None and isinstance(repo_resolver, RepoResolver):
        return _resolution_transition_response("summarize_sample")
    active_store = ctx.sqlite_store if ctx is not None else sqlite_store

    if lazy_summarizer is None or not lazy_summarizer.can_summarize():
        return _summary_unavailable(lazy_summarizer)

    if active_store is None:
        return [
            types.TextContent(
                type="text", text=_ensure_response({"error": "sqlite_store not initialized"})
            )
        ]

    db_path = active_store.db_path
    origins: set[tuple[str | None, str | None]] = set()

    with _sqlite3.connect(db_path) as _conn:
        if paths_arg:
            placeholders = ",".join("?" * len(paths_arg))
            file_rows = _conn.execute(
                f"SELECT id, path, language FROM files WHERE path IN ({placeholders})",
                paths_arg,
            ).fetchall()
        else:
            file_rows = _conn.execute(
                "SELECT id, path, language FROM files ORDER BY RANDOM() LIMIT ?",
                # With roots, choose among the files that may be shown; -1 means all.
                (-1 if configured_roots() else n_arg,),
            ).fetchall()
    # A stored path is relative to the repository, but is opened from the working directory.
    root = ctx.workspace_root if ctx is not None else None
    allowed_rows = (row for row in file_rows if may_show(row[1], root) and may_show(row[1]))
    # Stop checking after n files; the rows are in random order already.
    file_rows = list(islice(allowed_rows, None if paths_arg or n_arg < 0 else n_arg))

    file_results = []
    total_chunks = 0
    # Rows this request itself stored, for refusal envelopes (#145).
    total_committed = 0

    for file_id, file_path, language in file_rows:
        if persist_flag and _write_blocked(repo_resolver, ctx):
            # Recheck right before each persisted file (#145).
            return _rebuild_in_progress_response(
                "summarize_sample",
                _classify_ctx(repo_resolver, scope_arg),
                files=file_results,
                total_chunks=total_committed,
                committed=total_committed,
            )
        try:
            with open(file_path, encoding="utf-8", errors="replace") as _fh:
                file_content = _fh.read()
        except OSError:
            file_results.append({"file_path": file_path, "error": "Could not read file"})
            continue

        with _sqlite3.connect(db_path) as _conn:
            # Fail closed on scheme-dependent reads (CHUNKERSAFE Lane A): refuse to
            # read code_chunks rows across an incompatible/rebuilding scheme.
            assert_chunk_scheme_readable(_conn)
            chunk_rows = _conn.execute(
                """SELECT c.chunk_id, c.line_start, c.line_end,
                          c.content, c.node_type, c.parent_chunk_id,
                          c.language, c.symbol_id, s.name AS symbol
                   FROM code_chunks c
                   LEFT JOIN symbols s ON c.symbol_id = s.id
                   WHERE c.file_id = ?
                   ORDER BY c.chunk_index, c.line_start""",
                (file_id,),
            ).fetchall()

        chunks = [
            {
                "chunk_id": r[0],
                "line_start": r[1],
                "line_end": r[2],
                "content": r[3],
                "node_type": r[4],
                "parent_chunk_id": r[5],
                "language": r[6] or language,
                "symbol_id": r[7],
            }
            for r in chunk_rows
        ]
        symbol_map = {r[7]: r[8] for r in chunk_rows if r[7] and r[8]}

        settings = Settings.from_environment()
        profile_id = settings.get_semantic_default_profile()
        summarizer = FileBatchSummarizer(
            db_path=db_path,
            qdrant_client=None,
            session=current_session,
            client_name=client_name,
            summarization_config={
                **settings.get_profile_summarization_config(profile_id),
                "profile_id": profile_id,
            },
            # Checked at the write itself, after the provider call (#145).
            write_fence=_write_fence(repo_resolver, ctx) if persist_flag else None,
        )

        try:
            summary_result = await summarizer.summarize_file_chunks(
                file_id=file_id,
                file_path=file_path,
                file_content=file_content,
                chunks=chunks,
                symbol_map=symbol_map,
                persist=persist_flag,
            )
        except Exception:
            file_results.append({"file_path": file_path, "error": "Could not summarize file"})
            continue

        file_work = getattr(summary_result, "work", SummaryWork())
        descriptions = getattr(summary_result, "local_descriptions", ())
        summaries = summary_result.summaries
        if descriptions:
            origins.add(("local_syntax", "local_syntax"))
        origins.update(
            (getattr(s, "provider_name", None), getattr(s, "llm_model", None)) for s in summaries
        )
        chunk_meta = {c["chunk_id"]: c for c in chunks}
        summary_list = []
        for s in summaries:
            meta = chunk_meta.get(s.chunk_id, {})
            sym_name = symbol_map.get(meta.get("symbol_id")) or meta.get("node_type") or s.chunk_id
            summary_list.append(
                {
                    "symbol": sym_name,
                    "lines": f"{meta.get('line_start', '?')}-{meta.get('line_end', '?')}",
                    "summary": s.summary,
                }
            )

        total_chunks += len(summaries) if not persist_flag else summary_result.summaries_written
        committed = int(getattr(summary_result, "summaries_committed", 0) or 0)
        total_committed += committed
        file_results.append(
            {
                "file_path": file_path,
                "chunk_count": len(summaries),
                "chunks_attempted": summary_result.chunks_attempted,
                # Legacy preview counts returned summaries. Only commits mutate SQLite.
                "summaries_written": (
                    summary_result.summaries_written if persist_flag else len(summaries)
                ),
                "authoritative_chunks": summary_result.authoritative_chunks,
                "missing_chunk_ids": list(summary_result.missing_chunk_ids),
                "remaining_chunks": summary_result.remaining_chunks,
                "scope_drained": summary_result.scope_drained,
                "blocked_call_reason": summary_result.blocked_call_reason,
                "summaries": summary_list,
                "local_descriptions": [vars(d) for d in descriptions],
                "summary_work": {**file_work.to_dict(), "summaries_committed": committed},
            }
        )
        if persist_flag and (
            getattr(summary_result, "write_fenced", False)
            or getattr(summary_result, "write_busy", False)
        ):
            # A rebuild began, or another writer held the lock, during the
            # provider call: this file's summaries were not stored (#145).
            refuse = (
                _rebuild_in_progress_response
                if getattr(summary_result, "write_fenced", False)
                else _writer_busy_response
            )
            return refuse(
                "summarize_sample",
                _classify_ctx(repo_resolver, scope_arg),
                files=file_results,
                total_chunks=total_committed,
                committed=total_committed,
            )

    return [
        types.TextContent(
            type="text",
            text=_ensure_response(
                {
                    "files_processed": len(file_results),
                    "total_chunks": total_chunks,
                    "model_used": next(iter(origins))[1] if len(origins) == 1 else None,
                    "persisted": persist_flag,
                    "files": file_results,
                }
            ),
        )
    ]
