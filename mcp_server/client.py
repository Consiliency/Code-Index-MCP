"""Local programmatic Python client for indexed repository access."""

from __future__ import annotations

import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Sequence

from mcp_server.cli.bootstrap import initialize_stateless_services
from mcp_server.config.env_vars import get_index_git_timeout_seconds
from mcp_server.config.index_config import indexing_disabled, indexing_disabled_message
from mcp_server.config.settings import refusal_reason
from mcp_server.core.ignore_patterns import build_walker_filter
from mcp_server.core.repo_context import RepoContext
from mcp_server.core.repo_resolver import RepoResolver, run_repository_mutation
from mcp_server.dispatcher.protocol import DispatcherProtocol, RoleRequest
from mcp_server.dispatcher.simple_dispatcher import REINDEX_UNSUPPORTED, SimpleDispatcher
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadiness,
    SemanticReadiness,
    SemanticReadinessState,
    fresh_readiness,
    readiness_queryable,
    readiness_snapshot,
    renewed_readiness_snapshot,
)
from mcp_server.indexing.decision_policy import ROLES, Role
from mcp_server.security.path_allowlist import nothing_found
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.storage.store_registry import StoreRegistry
from mcp_server.utils.query_model_use import track_model_use

from .client_types import (
    ClientReindexResult,
    ClientSearchMatch,
    ClientSearchOptions,
    ClientSearchResult,
    ClientStatusResult,
    ClientSymbolResult,
    IndexUnavailable,
    SearchRequestError,
    validate_search_mode,
)


class ClientValidationError(ValueError):
    def __init__(self, error: str, details: str, *, allowed_categories: list[str] | None = None):
        super().__init__(details)
        self.error = error
        self.details = details
        self.allowed_categories = allowed_categories or []


def _as_tuple(values: Sequence[str] | str | None) -> tuple[str, ...]:
    if values in (None, "", []):
        return ()
    if isinstance(values, str):
        return tuple(item.strip() for item in values.split(",") if item.strip())
    return tuple(str(item).strip() for item in values if str(item).strip())


def build_search_options(
    *,
    query: str,
    repository: str | Path | None = None,
    semantic: bool = False,
    fuzzy: bool = False,
    limit: int = 20,
    source_type: str | None = None,
    friction_categories: Sequence[str] | str | None = None,
    history_labels: Sequence[str] | str | None = None,
    history_repos: Sequence[str] | str | None = None,
    include_source_metadata: bool = False,
    role: Role | None = None,
) -> ClientSearchOptions:
    try:
        return ClientSearchOptions(
            query=query,
            role=role,
            repository=str(repository) if repository is not None else None,
            semantic=semantic,
            fuzzy=fuzzy,
            limit=limit,
            source_type=source_type,  # type: ignore[arg-type]
            friction_categories=_as_tuple(friction_categories),
            history_labels=_as_tuple(history_labels),
            history_repos=_as_tuple(history_repos),
            include_source_metadata=include_source_metadata,
        )
    except ValueError as exc:
        if str(exc).startswith("role must"):
            raise ClientValidationError("Invalid query", str(exc)) from exc
        if str(exc) == "'query' parameter is required":
            raise ClientValidationError(
                "Invalid query",
                "'query' parameter is required",
            ) from exc
        if "Unknown friction category" in str(exc):
            from mcp_server.indexing.source_metadata import FRICTION_CATEGORIES

            raise ClientValidationError(
                "Invalid friction categories",
                str(exc),
                allowed_categories=list(FRICTION_CATEGORIES),
            ) from exc
        if str(exc).startswith("'") or "SourceType" in str(exc):
            raise ClientValidationError(
                "Invalid source type",
                "source_type must be 'friction' or 'history' when provided",
            ) from exc
        raise


def _index_unavailable(readiness: Any) -> IndexUnavailable:
    return IndexUnavailable(
        readiness=readiness.to_dict(),
        message="Indexed search is available only when repository readiness is ready.",
        remediation=readiness.remediation,
    )


def _check_query_generation(
    repo_resolver: RepoResolver | None,
    ctx: RepoContext | None,
    readiness: RepositoryReadiness | None,
    *,
    fresh: bool,
) -> tuple[RepositoryReadiness | None, IndexUnavailable | None]:
    """Keep admission in the snapshot and use the final observation for results.

    A refusal from here has an empty readiness; see ``query_was_overtaken``.
    """
    if not isinstance(repo_resolver, RepoResolver):
        return readiness, None
    if ctx is not None:
        if fresh:
            current = repo_resolver.fresh_query_readiness(ctx, readiness)
            if current is not None:
                return current, None
        elif repo_resolver.is_current(ctx):
            return readiness, None
    return None, IndexUnavailable(
        readiness={},
        message="Repository generation changed during query admission or execution.",
        remediation="Re-check readiness and retry against the current generation.",
    )


def query_was_overtaken(unavailable: IndexUnavailable | None) -> bool:
    """Whether the index or the checkout changed under the query, whose state is not yet known."""
    return unavailable is not None and not unavailable.readiness


def current_readiness(repo_resolver: Any, selector: str) -> RepositoryReadiness | None:
    """Observe the state that a refused query names, if it can be read."""
    try:
        with fresh_readiness():
            readiness = repo_resolver.classify(selector)
    except Exception:
        return None
    return readiness if isinstance(readiness, RepositoryReadiness) else None


def _answer_from_current_generation[Answer: (ClientSearchResult, ClientSymbolResult)](
    run: Callable[[], Answer],
    repo_resolver: Any,
    selector: str,
    cancelled: Callable[[], bool] | None = None,
) -> Answer:
    """Run a read-only query, and once more if its index or checkout changed meanwhile.

    Each run resolves the repository itself, so an answer never mixes generations.
    One git observation per checkout admits a run and builds its context; only the
    recheck after the query observes git again (#145).
    """
    with track_model_use() as use:
        with readiness_snapshot():
            answer = run()
        if cancelled is not None and cancelled():
            return answer
        if query_was_overtaken(answer.index_unavailable) and use.repeatable:
            with renewed_readiness_snapshot():
                answer = run()
    unavailable = answer.index_unavailable
    if unavailable is None or not query_was_overtaken(unavailable):
        return answer
    current = current_readiness(repo_resolver, selector)
    if current is None:
        return answer
    state = current.to_dict()
    # A state of ``ready`` needs no repair, only another try.
    remediation = (not current.ready and current.remediation) or unavailable.remediation
    unavailable = replace(unavailable, readiness=state, remediation=remediation)
    if isinstance(answer, ClientSearchResult):
        answer = replace(answer, remediation=remediation)
    return replace(answer, readiness=state, index_unavailable=unavailable)


def _unavailable_search(
    options: ClientSearchOptions, unavailable: IndexUnavailable
) -> ClientSearchResult:
    return ClientSearchResult(
        query=options.query,
        message=unavailable.message,
        readiness=unavailable.readiness,
        index_unavailable=unavailable,
        code=unavailable.code,
        safe_fallback=unavailable.safe_fallback,
        remediation=unavailable.remediation,
        semantic_requested=options.semantic,
        source_type=options.source_type,
        friction_categories=options.friction_categories,
        history_labels=options.history_labels,
        history_repos=options.history_repos,
        include_source_metadata=options.include_source_metadata,
    )


def _resolve_readiness(
    repo_resolver: RepoResolver,
    repository: str | None,
    *,
    workspace_root: Path | None = None,
) -> Any:
    if repository:
        target = repository
    else:
        target = str(workspace_root or Path.cwd())
    readiness = repo_resolver.classify(target)

    registry = getattr(repo_resolver, "_registry", None)
    repo_id = getattr(readiness, "repository_id", None)
    if registry is not None and repo_id is not None:
        try:
            registry.update_git_state(repo_id)
        except Exception:
            return readiness
        return repo_resolver.classify(target)

    return readiness


def _resolve_ctx(
    repo_resolver: RepoResolver,
    repository: str | None,
    *,
    workspace_root: Path | None = None,
) -> RepoContext | None:
    if repository:
        target = repository
    else:
        target = str(workspace_root or Path.cwd())
    try:
        return (
            repo_resolver.resolve_ready(target)
            if isinstance(repo_resolver, RepoResolver)
            else repo_resolver.resolve(target)
        )
    except Exception:
        return None


def _search_kwargs(
    options: ClientSearchOptions, role_request: RoleRequest | None = None
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "semantic": options.semantic,
        "fuzzy": options.fuzzy,
        "limit": options.limit,
    }
    if options.role is not None:
        kwargs["role"] = options.role
        if role_request is not None:
            kwargs["role_request"] = role_request
    if (
        options.source_type is not None
        or options.friction_categories
        or options.history_labels
        or options.history_repos
        or options.include_source_metadata
    ):
        kwargs["source_type"] = options.source_type.value if options.source_type else None
        kwargs["friction_categories"] = list(options.friction_categories)
        if options.history_labels:
            kwargs["history_labels"] = list(options.history_labels)
        if options.history_repos:
            kwargs["history_repos"] = list(options.history_repos)
        kwargs["include_source_metadata"] = options.include_source_metadata
    return kwargs


def _search_match_from_raw(raw: Any) -> ClientSearchMatch:
    if isinstance(raw, dict):
        return ClientSearchMatch(
            file=str(raw.get("file", "")),
            line=raw.get("line"),
            line_end=raw.get("line_end"),
            symbol=raw.get("symbol"),
            snippet=raw.get("snippet"),
            last_indexed=raw.get("last_modified"),
            source_metadata=raw.get("source_metadata"),
            semantic_source=raw.get("semantic_source"),
            semantic_profile_id=raw.get("semantic_profile_id"),
            semantic_collection_name=raw.get("semantic_collection_name"),
            language=raw.get("language"),
            _snippet_line=raw.get("_snippet_line"),
        )
    return ClientSearchMatch(
        file=str(getattr(raw, "file", "")),
        line=getattr(raw, "line", None),
        line_end=getattr(raw, "line_end", None),
        symbol=getattr(raw, "symbol", None),
        snippet=getattr(raw, "snippet", None),
        last_indexed=getattr(raw, "last_modified", None),
        source_metadata=getattr(raw, "source_metadata", None),
        semantic_source=getattr(raw, "semantic_source", None),
        semantic_profile_id=getattr(raw, "semantic_profile_id", None),
        semantic_collection_name=getattr(raw, "semantic_collection_name", None),
        language=getattr(raw, "language", None),
    )


def _search_error(
    options: ClientSearchOptions, code: str, message: str, readiness: Any = None
) -> ClientSearchResult:
    return ClientSearchResult(
        query=options.query,
        message=message,
        code=code,
        readiness=readiness.to_dict() if readiness is not None else None,
        semantic_requested=options.semantic,
        source_type=options.source_type,
        friction_categories=options.friction_categories,
        history_labels=options.history_labels,
        history_repos=options.history_repos,
        include_source_metadata=options.include_source_metadata,
    )


def execute_search_service(
    *,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver | None,
    options: ClientSearchOptions,
    workspace_root: Path | None = None,
    ctx: RepoContext | None = None,
    role_request: RoleRequest | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> ClientSearchResult:
    """Search one repository; ``cancelled`` says that nobody waits for a second run."""
    if options.role is not None:
        if type(options.role) is not str or options.role not in ROLES:
            raise ClientValidationError("Invalid query", "Invalid search role")
        role_request = role_request or RoleRequest()
        if options.semantic:
            # Readiness can refuse a semantic request before dispatch.
            role_request.skip("unsupported_role")
    else:
        role_request = None
    try:
        validate_search_mode(
            semantic=options.semantic,
            fuzzy=options.fuzzy,
            filtered=bool(
                options.source_type
                or options.friction_categories
                or options.history_labels
                or options.history_repos
            ),
        )
    except SearchRequestError as exc:
        return _search_error(options, exc.code, str(exc))
    skipped = role_request.diagnostics if role_request is not None else None

    def run() -> ClientSearchResult:
        if role_request is not None:
            role_request.diagnostics = skipped
        return _execute_search_service(
            dispatcher=dispatcher,
            repo_resolver=repo_resolver,
            options=options,
            workspace_root=workspace_root,
            ctx=ctx,
            role_request=role_request,
        )

    if ctx is not None:
        # Only the caller that resolved this context can resolve it again.
        with readiness_snapshot():
            return run()
    return _answer_from_current_generation(
        run,
        repo_resolver,
        options.repository or str(workspace_root or Path.cwd()),
        cancelled,
    )


def _execute_search_service(
    *,
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver | None,
    options: ClientSearchOptions,
    workspace_root: Path | None,
    ctx: RepoContext | None,
    role_request: RoleRequest | None,
) -> ClientSearchResult:
    readiness = (
        _resolve_readiness(repo_resolver, options.repository, workspace_root=workspace_root)
        if repo_resolver is not None
        else None
    )
    # ``queryable`` also admits stale_commit while a live rebuild indexes a
    # newer commit; the result then carries that stale readiness (#145).
    if readiness is not None and not readiness_queryable(readiness):
        unavailable: IndexUnavailable | None = _index_unavailable(readiness)
        return _unavailable_search(options, unavailable)

    if ctx is None and repo_resolver is not None:
        ctx = _resolve_ctx(repo_resolver, options.repository, workspace_root=workspace_root)
    readiness, unavailable = _check_query_generation(repo_resolver, ctx, readiness, fresh=False)
    if unavailable is not None:
        return _unavailable_search(options, unavailable)
    if ctx is None:
        raise RuntimeError("Repository context could not be resolved")

    def dispatch() -> ClientSearchResult:
        return _search_in_generation(
            dispatcher, repo_resolver, options, ctx, readiness, role_request
        )

    if not options.semantic or not isinstance(ctx.sqlite_store, SQLiteStore):
        return dispatch()

    # In-place summary replacement can exchange points without changing the
    # generation, collection, or any of the readiness counts. Guard misses too.
    store = ctx.sqlite_store
    try:
        with store.observe_query_commits() as changed:
            result = dispatch()
            if result.code or result.index_unavailable or not changed():
                return result
    except sqlite3.Error:
        return _search_error(
            options, "semantic_search_failed", "Could not verify the semantic index.", readiness
        )
    current = ReadinessClassifier.classify_semantic_registered(ctx.registry_entry, store)
    if current.ready:
        current = replace(
            current,
            state=SemanticReadinessState.SEMANTIC_STALE,
            remediation="Retry the query against the updated semantic index.",
        )
    return replace(
        result,
        results=(),
        rerank={**result.rerank, "returned_count": 0} if result.rerank is not None else None,
        code="semantic_not_ready",
        semantic_readiness=current.to_dict(),
        message="Index changed during semantic search. Retry the query.",
        semantic_fallback_status="refused_not_ready",
    )


def _search_in_generation(
    dispatcher: DispatcherProtocol,
    repo_resolver: RepoResolver | None,
    options: ClientSearchOptions,
    ctx: RepoContext,
    readiness: RepositoryReadiness | None,
    role_request: RoleRequest | None,
) -> ClientSearchResult:
    semantic_readiness: SemanticReadiness | None = None
    if options.semantic:
        semantic_readiness = ReadinessClassifier.classify_semantic_registered(
            ctx.registry_entry,
            ctx.sqlite_store,
        )
        if not semantic_readiness.ready:
            return ClientSearchResult(
                query=options.query,
                message="Semantic search requested, but enriched semantic vectors are not ready.",
                code="semantic_not_ready",
                semantic_requested=True,
                rerank=role_request.diagnostics if role_request else None,
                semantic_source="semantic",
                semantic_profile_id=semantic_readiness.profile_id,
                semantic_collection_name=semantic_readiness.collection_name,
                semantic_fallback_status="refused_not_ready",
                semantic_readiness=semantic_readiness.to_dict(),
                readiness=readiness.to_dict() if readiness is not None else None,
                source_type=options.source_type,
                friction_categories=options.friction_categories,
                history_labels=options.history_labels,
                history_repos=options.history_repos,
                include_source_metadata=options.include_source_metadata,
            )

    try:
        hits = dispatcher.search(ctx, options.query, **_search_kwargs(options, role_request))
        matches = tuple(_search_match_from_raw(item) for item in hits)
        if semantic_readiness is not None:
            for match in matches:
                if (
                    match.semantic_source != "semantic"
                    or match.semantic_profile_id not in (None, semantic_readiness.profile_id)
                    or match.semantic_collection_name
                    not in (None, semantic_readiness.collection_name)
                ):
                    raise RuntimeError("Semantic result provenance differs from admitted index")
    except Exception as exc:
        readiness, unavailable = _check_query_generation(repo_resolver, ctx, readiness, fresh=True)
        if unavailable is not None:
            return _unavailable_search(options, unavailable)
        if isinstance(exc, SearchRequestError):
            return _search_error(options, exc.code, str(exc), readiness)
        if options.semantic:
            return ClientSearchResult(
                query=options.query,
                message="Semantic search failed at runtime; lexical fallback was not used.",
                details=refusal_reason(exc),
                code="semantic_search_failed",
                semantic_requested=True,
                rerank=role_request.diagnostics if role_request else None,
                semantic_source="semantic",
                semantic_profile_id=getattr(semantic_readiness, "profile_id", None),
                semantic_collection_name=getattr(semantic_readiness, "collection_name", None),
                semantic_fallback_status="failed_runtime",
                semantic_readiness=(
                    semantic_readiness.to_dict() if semantic_readiness is not None else None
                ),
                readiness=readiness.to_dict() if readiness is not None else None,
                source_type=options.source_type,
                friction_categories=options.friction_categories,
                history_labels=options.history_labels,
                history_repos=options.history_repos,
                include_source_metadata=options.include_source_metadata,
            )
        return _search_error(
            options,
            "search_failed",
            "The search service could not complete the request.",
            readiness,
        )

    readiness, unavailable = _check_query_generation(repo_resolver, ctx, readiness, fresh=True)
    if unavailable is not None:
        return _unavailable_search(options, unavailable)
    rerank = role_request.diagnostics if role_request else None
    if rerank is not None:
        rerank = {**rerank, "returned_count": len(matches)}
    return ClientSearchResult(
        query=options.query,
        results=matches,
        message=None if matches else nothing_found("No results found in index"),
        readiness=readiness.to_dict() if readiness is not None else None,
        semantic_requested=options.semantic,
        semantic_source="semantic" if options.semantic else None,
        semantic_profile_id=getattr(semantic_readiness, "profile_id", None),
        semantic_collection_name=getattr(semantic_readiness, "collection_name", None),
        semantic_fallback_status="not_attempted" if options.semantic else None,
        semantic_readiness=(
            semantic_readiness.to_dict() if semantic_readiness is not None else None
        ),
        source_type=options.source_type,
        friction_categories=options.friction_categories,
        history_labels=options.history_labels,
        history_repos=options.history_repos,
        include_source_metadata=options.include_source_metadata,
        coverage=_degraded_coverage(readiness),
        rerank=rerank,
    )


def _degraded_coverage(readiness: Any) -> dict[str, Any] | None:
    """Readiness ``coverage`` when degraded, else None (#117)."""
    coverage = getattr(readiness, "coverage", None)
    if isinstance(coverage, dict) and coverage.get("state") == "degraded":
        return coverage
    return None


def search_result_for_gateway(result: ClientSearchResult) -> list[dict[str, Any]]:
    if result.code:
        # Never project an unhandled service refusal into an authoritative miss.
        raise RuntimeError(result.code)
    return [
        {
            key: value
            for key, value in {
                "file": item.file,
                "line": item.line,
                "line_end": item.line_end,
                "symbol": item.symbol,
                "snippet": item.snippet,
                "_snippet_line": item._snippet_line,
                "last_indexed": item.last_indexed,
                "source_metadata": item.source_metadata,
            }.items()
            if value is not None
        }
        for item in result.results
    ]


def _committed_target(ctx: RepoContext, requested: Path) -> Path | None:
    """Resolve a scoped Python request against the admitted repository and commit."""
    try:
        root = ctx.workspace_root.resolve(strict=True)
        lexical = root / requested
        target = lexical.resolve(strict=True)
        # A scoped request names a committed path, not an alias to a different
        # scope (possibly the whole repository).
        if target != lexical:
            return None
        relative = target.relative_to(root)
        if target == root:
            return target
        if not (target.is_file() or target.is_dir()):
            return None
        # The manager checks this same commit again under its writer lock.
        # Exact literal paths keep wildcard characters in filenames inert.
        entry = subprocess.run(
            [
                "git",
                "--literal-pathspecs",
                "ls-tree",
                "-z",
                ctx.registry_entry.last_indexed_commit,
                "--",
                relative.as_posix(),
            ],
            cwd=root,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=get_index_git_timeout_seconds(),
        ).stdout
    except OSError, ValueError, RuntimeError, subprocess.SubprocessError:
        return None
    mode = entry.partition(b" ")[0]
    if mode not in ({b"100644", b"100755"} if target.is_file() else {b"040000"}):
        return None
    return target


class IndexItClient:
    def __init__(
        self,
        *,
        workspace_root: str | Path | None = None,
        registry_path: str | Path | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        self.registry_path = Path(registry_path).resolve() if registry_path else None
        self._repo_resolver: RepoResolver | None = None
        self._dispatcher: DispatcherProtocol | None = None
        self._owned_store_registry: StoreRegistry | None = None
        self._close_failed = False

    def __enter__(self) -> IndexItClient:
        self._ensure_services()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self._owned_store_registry is not None:
            shutdown = getattr(self._dispatcher, "shutdown", None)
            try:
                try:
                    if shutdown is not None:
                        shutdown()
                finally:
                    self._owned_store_registry.shutdown()
            except Exception:
                self._close_failed = True
                raise
            self._owned_store_registry = None
        self._repo_resolver = None
        self._dispatcher = None
        self._close_failed = False

    def _ensure_services(self) -> None:
        if self._close_failed:
            raise RuntimeError("Client cleanup is incomplete; retry close before using services")
        if self._dispatcher is not None and self._repo_resolver is not None:
            return
        self._owned_store_registry, self._repo_resolver, self._dispatcher, _, _ = (
            initialize_stateless_services(registry_path=self.registry_path)
        )

    @property
    def dispatcher(self) -> DispatcherProtocol:
        self._ensure_services()
        assert self._dispatcher is not None
        return self._dispatcher

    @property
    def repo_resolver(self) -> RepoResolver:
        self._ensure_services()
        assert self._repo_resolver is not None
        return self._repo_resolver

    def search_code(self, options: ClientSearchOptions) -> ClientSearchResult:
        return execute_search_service(
            dispatcher=self.dispatcher,
            repo_resolver=self.repo_resolver,
            options=options,
            workspace_root=self.workspace_root,
        )

    def symbol_lookup(
        self,
        symbol: str,
        *,
        repository: str | Path | None = None,
    ) -> ClientSymbolResult:
        return _answer_from_current_generation(
            lambda: self._symbol_lookup(symbol, repository=repository),
            self.repo_resolver,
            str(repository or self.workspace_root or Path.cwd()),
        )

    def _symbol_lookup(
        self,
        symbol: str,
        *,
        repository: str | Path | None = None,
    ) -> ClientSymbolResult:
        readiness = _resolve_readiness(
            self.repo_resolver,
            str(repository) if repository is not None else None,
            workspace_root=self.workspace_root,
        )
        if readiness is not None and not readiness_queryable(readiness):
            return ClientSymbolResult(
                symbol=symbol,
                found=False,
                message="Indexed search is available only when repository readiness is ready.",
                readiness=readiness.to_dict(),
                index_unavailable=_index_unavailable(readiness),
            )
        ctx = _resolve_ctx(
            self.repo_resolver,
            str(repository) if repository is not None else None,
            workspace_root=self.workspace_root,
        )
        readiness, unavailable = _check_query_generation(
            self.repo_resolver, ctx, readiness, fresh=False
        )
        if unavailable is not None:
            return ClientSymbolResult(
                symbol=symbol,
                found=False,
                index_unavailable=unavailable,
                message=unavailable.message,
            )
        if ctx is None:
            return ClientSymbolResult(
                symbol=symbol, found=False, message="Repository context could not be resolved"
            )
        try:
            result = self.dispatcher.lookup(ctx, symbol)
        except Exception:
            _, unavailable = _check_query_generation(self.repo_resolver, ctx, readiness, fresh=True)
            if unavailable is None:
                raise
            return ClientSymbolResult(
                symbol=symbol,
                found=False,
                index_unavailable=unavailable,
                message=unavailable.message,
            )
        readiness, unavailable = _check_query_generation(
            self.repo_resolver, ctx, readiness, fresh=True
        )
        if unavailable is not None:
            return ClientSymbolResult(
                symbol=symbol,
                found=False,
                index_unavailable=unavailable,
                message=unavailable.message,
            )
        if not result:
            return ClientSymbolResult(
                symbol=symbol,
                found=False,
                message=nothing_found(f"Symbol '{symbol}' not found in index"),
                readiness=readiness.to_dict() if readiness is not None else None,
            )
        if isinstance(result, dict):
            return ClientSymbolResult(
                symbol=result.get("symbol", symbol),
                found=True,
                kind=result.get("kind"),
                language=result.get("language"),
                signature=result.get("signature"),
                doc=result.get("doc"),
                defined_in=result.get("defined_in"),
                line=result.get("line") or result.get("start_line"),
                span=result.get("span"),
                readiness=readiness.to_dict() if readiness is not None else None,
            )
        return ClientSymbolResult(
            symbol=getattr(result, "symbol", symbol),
            found=True,
            kind=getattr(result, "kind", None),
            language=getattr(result, "language", None),
            signature=getattr(result, "signature", None),
            doc=getattr(result, "doc", None),
            defined_in=getattr(result, "defined_in", None),
            line=getattr(result, "line", getattr(result, "start_line", None)),
            span=getattr(result, "span", None),
            readiness=readiness.to_dict() if readiness is not None else None,
        )

    def reindex(
        self,
        *,
        path: str | Path | None = None,
        repository: str | Path | None = None,
    ) -> ClientReindexResult:
        requested = Path(path).expanduser() if path is not None else None
        if repository is not None:
            scope = str(repository)
        elif requested is not None and requested.is_absolute():
            scope = str(requested)
        else:
            scope = str(self.workspace_root or Path.cwd())
        if isinstance(self.dispatcher, SimpleDispatcher):
            # A build would take the index out of service before it fails.
            return ClientReindexResult(
                path=str(path) if path is not None else scope,
                mode=None,
                mutation_performed=False,
                message=REINDEX_UNSUPPORTED,
            )
        readiness = self.repo_resolver.classify(scope)
        if readiness is not None and not readiness.ready:
            return ClientReindexResult(
                path=str(path) if path is not None else scope,
                mode=None,
                mutation_performed=False,
                message="reindex is available only when repository readiness is ready.",
                index_unavailable=_index_unavailable(readiness),
            )
        ctx = _resolve_ctx(self.repo_resolver, scope, workspace_root=self.workspace_root)
        if ctx is None:
            return ClientReindexResult(
                path=str(path) if path is not None else scope,
                mode=None,
                mutation_performed=False,
                message="Repository context could not be resolved",
            )
        if indexing_disabled(ctx.workspace_root):
            return ClientReindexResult(
                path=str(path) if path is not None else scope,
                mode=None,
                mutation_performed=False,
                message=indexing_disabled_message(ctx.workspace_root),
            )
        target_path = (
            _committed_target(ctx, requested) if requested is not None else ctx.workspace_root
        )
        if target_path is None:
            return ClientReindexResult(
                path=str(path),
                mode=None,
                mutation_performed=False,
                message="Choose an existing file or directory committed in the selected repository.",
            )
        if target_path.is_file():
            admission = getattr(self.dispatcher, "index_admission_reason", None)
            if callable(admission):
                root = ctx.workspace_root
                reason = admission(ctx.repo_id, target_path, root, build_walker_filter(root))
                if isinstance(reason, str) and reason:
                    return ClientReindexResult(
                        path=str(target_path),
                        mode=None,
                        mutation_performed=False,
                        message="The selected file is excluded by repository policy or plugin support.",
                    )
            result = run_repository_mutation(
                self.repo_resolver,
                ctx,
                lambda current: self.dispatcher.index_file(current, target_path),
            )
            indexed_files = int(getattr(result, "status", None) == "indexed")
            return ClientReindexResult(
                path=str(target_path),
                mode="file",
                mutation_performed=True,
                indexed_files=indexed_files,
                message=(
                    f"Reindexed file: {target_path}"
                    if indexed_files
                    else "File unchanged; index generation refreshed"
                ),
            )

        def index_directory(current):
            stats = self.dispatcher.index_directory(current, target_path, recursive=True)
            stats["lexical_rows"] = current.sqlite_store.rebuild_fts_code()
            return stats

        stats = run_repository_mutation(self.repo_resolver, ctx, index_directory)
        lexical_rows = stats["lexical_rows"]
        return ClientReindexResult(
            path=str(target_path),
            mode="merge",
            mutation_performed=True,
            indexed_files=stats.get("indexed_files"),
            ignored_files=stats.get("ignored_files"),
            failed_files=stats.get("failed_files"),
            total_files=stats.get("total_files"),
            by_language=stats.get("by_language"),
            lexical_rows=lexical_rows,
        )

    def get_status(
        self,
        *,
        repository: str | Path | None = None,
    ) -> ClientStatusResult:
        readiness = _resolve_readiness(
            self.repo_resolver,
            str(repository) if repository is not None else None,
            workspace_root=self.workspace_root,
        )
        if readiness is not None and not readiness.ready:
            return ClientStatusResult(
                status="index_unavailable",
                dispatcher_type=self.dispatcher.__class__.__name__,
                statistics={},
                health={},
                readiness=readiness.to_dict(),
                index_unavailable=_index_unavailable(readiness),
            )
        ctx = _resolve_ctx(
            self.repo_resolver,
            str(repository) if repository is not None else None,
            workspace_root=self.workspace_root,
        )
        if ctx is None:
            return ClientStatusResult(
                status="unknown",
                dispatcher_type=self.dispatcher.__class__.__name__,
                statistics={},
                health={},
                readiness=readiness.to_dict() if readiness is not None else None,
            )
        stats = self.dispatcher.get_statistics(ctx)
        health = self.dispatcher.health_check(ctx)
        return ClientStatusResult(
            status=health.get("status", "operational"),
            dispatcher_type=self.dispatcher.__class__.__name__,
            statistics=stats,
            health=health,
            readiness=readiness.to_dict() if readiness is not None else None,
        )


def open_client(
    *,
    workspace_root: str | Path | None = None,
    registry_path: str | Path | None = None,
) -> IndexItClient:
    return IndexItClient(workspace_root=workspace_root, registry_path=registry_path)
