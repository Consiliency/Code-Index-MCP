"""MCP stdio server runner — IF-0-P2B-3 / IF-0-P18-3 implementation.

Wires the MCP Server, list_tools(), and call_tool() dispatcher using
tool_handlers. Invoked by server_commands:stdio() and the shim at
scripts/cli/mcp_server_cli.py.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import faulthandler
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional, Sequence

import anyio
import jsonschema
import mcp.types as types
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError

from mcp_server import __version__
from mcp_server.cli import tool_handlers
from mcp_server.cli.bootstrap import initialize_stateless_services, timeout, validate_index
from mcp_server.cli.handshake import HandshakeGate
from mcp_server.cli.task_reindex import (
    REINDEX_CANCELLED_INDEX_KEPT,
    REINDEX_CANCELLED_NEEDS_REBUILD,
    REINDEX_CANCELLED_PUBLISHED,
    REINDEX_CANCELLED_UNPUBLISHED,
    REINDEX_OWNER_CHANGED_HINT,
    REINDEX_RECOVERY_HINT,
)
from mcp_server.cli.task_runtime import (
    SafeTaskProtocolError,
    TaskCreated,
    TaskRequest,
    TaskRuntime,
    tasks_capability,
)
from mcp_server.client_types import SEARCH_ERROR_LABELS
from mcp_server.config.index_folder import keep_out_of_git
from mcp_server.core.repo_resolver import (
    INDEX_KEPT_IN_SERVICE,
    INDEX_KEPT_NOT_CURRENT,
    NO_INDEX_IN_SERVICE,
)
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.dispatcher.simple_dispatcher import SimpleDispatcher
from mcp_server.health.repository_readiness import ReadinessClassifier, RepositoryReadinessState
from mcp_server.indexing.decision_policy import ROLES
from mcp_server.indexing.lock_registry import lock_registry
from mcp_server.metrics.prometheus_exporter import (
    PrometheusExporter,
    get_prometheus_exporter,
    record_tool_call,
)
from mcp_server.plugin_system import PluginManager
from mcp_server.storage.mcp_task_registry import MCPTaskRegistry, TaskCapacityError
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.index_discovery import IndexDiscovery
from mcp_server.watcher import FileWatcher
from mcp_server.watcher.ref_poller import RefPoller
from mcp_server.watcher_multi_repo import MultiRepositoryWatcher

logger = logging.getLogger(__name__)

# Server-level constants
_SERVER_NAME = "code-index-mcp-fast-search"
_PUBLIC_TOOL_NAMES = (
    "symbol_lookup",
    "search_code",
    "get_status",
    "list_plugins",
    "reindex",
    "write_summaries",
    "summarize_sample",
    "handshake",
)
_SHUTDOWN_GRACE_SECONDS = 3.0
# Whole seconds, for a process whose owned resources are already released. A worker
# thread may still be waiting out a request (by default, model probes time out after
# 10 seconds).
_EXIT_GRACE_SECONDS = 15
_FINALIZE_GRACE_SECONDS = 10
_SERVER_INSTRUCTIONS = (
    "This server provides a pre-built code index (BM25 + semantic vector search). "
    "Indexed search is authoritative when repository readiness is ready. "
    "Use get_status to inspect readiness, or honor an index_unavailable response from "
    "search_code or symbol_lookup. index_unavailable includes safe_fallback=native_search "
    "and remediation; use native search while following remediation such as reindex. "
    "Ready indexes with no matches return ordinary empty results or not_found."
)

try:
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as _pkg_version

    try:
        _SERVER_VERSION = _pkg_version("index-it-mcp")
    except PackageNotFoundError:
        _SERVER_VERSION = "unknown"
except Exception:
    _SERVER_VERSION = "unknown"

USE_SIMPLE_DISPATCHER = os.getenv("MCP_USE_SIMPLE_DISPATCHER", "false").lower() == "true"
PLUGIN_LOAD_TIMEOUT = int(os.getenv("MCP_PLUGIN_TIMEOUT", "5"))

# ---------------------------------------------------------------------------
# Module-level mutable state (7 globals + 2 aux)
# ---------------------------------------------------------------------------

dispatcher: EnhancedDispatcher | SimpleDispatcher | None = None
plugin_manager: PluginManager | None = None
sqlite_store: SQLiteStore | None = None
initialization_error: str | None = None
_file_watcher: FileWatcher | None = None
_indexing_thread: threading.Thread | None = None
_fts_rebuild_thread: threading.Thread | None = None
_indexing_total_files: int = 0
_indexing_started_at: Optional[float] = None
_repo_resolver: Any = None
_store_registry: Any = None
_git_index_manager: Any = None
_local_ctx: Any = None  # RepoContext for the local repo, built by initialize_services()
_task_registry: MCPTaskRegistry | None = None


class _LocalRepoResolver:
    """Minimal resolver that returns _local_ctx for any path, used when no registry is available."""

    def classify(self, path: Any) -> Any:
        if _local_ctx is None:
            return None
        return ReadinessClassifier.classify_registered(
            _local_ctx.registry_entry,
            requested_path=Path(path),
        )

    def resolve(self, path: Any) -> Any:
        return _local_ctx


_REPOSITORY_DESCRIPTION = "Exact registered repository ID, registered name, or registered path."
_PATH_OUTSIDE_ALLOWED_ROOTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"type": "string"},
        "code": {"const": "path_outside_allowed_roots"},
        "path": {"type": "string"},
        "allowed_roots": {"type": "array", "items": {"type": "string"}},
        "hint": {"type": "string"},
    },
    "required": ["error", "code", "path", "allowed_roots", "hint"],
    "additionalProperties": True,
}
_HANDSHAKE_REQUIRED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"type": "string"},
        "code": {"const": "handshake_required"},
    },
    "required": ["error", "code"],
    "additionalProperties": False,
}
_MISSING_PARAMETER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": "Missing parameter"},
        "details": {"type": "string"},
    },
    "required": ["error", "details"],
    "additionalProperties": False,
}
_INDEX_UNAVAILABLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": "Index unavailable"},
        "code": {"const": "index_unavailable"},
        "tool": {"type": "string"},
        "safe_fallback": {"const": "native_search"},
        "readiness": {"type": "object"},
        "message": {"type": "string"},
        "remediation": {"type": ["string", "array", "object", "null"]},
        "query": {"type": "string"},
        "symbol": {"type": "string"},
    },
    "required": ["error", "code", "tool", "safe_fallback", "readiness", "message"],
    "additionalProperties": True,
}
_SECONDARY_READINESS_REFUSAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "results": {"type": "array"},
        "code": {"type": "string"},
        "tool": {"type": "string"},
        "readiness": {"type": "object"},
        "message": {"type": "string"},
        "remediation": {"type": ["string", "array", "object", "null"]},
        "mutation_performed": {"type": "boolean"},
        "persisted": {"type": "boolean"},
    },
    "required": ["results", "code", "tool", "readiness", "message"],
    "additionalProperties": True,
}
_SEMANTIC_REFUSAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "results": {"const": []},
        "code": {"enum": ["semantic_not_ready", "semantic_search_failed"]},
        "query": {"type": "string"},
        "semantic_requested": {"const": True},
        "rerank": {"type": "object"},
        "semantic_source": {"const": "semantic"},
        "semantic_profile_id": {"type": ["string", "null"]},
        "semantic_collection_name": {"type": ["string", "null"]},
        "semantic_fallback_status": {"enum": ["refused_not_ready", "failed_runtime"]},
        "semantic_readiness": {"type": ["object", "null"]},
        "message": {"type": "string"},
        "remediation": {"type": ["string", "array", "object", "null"]},
        "details": {"type": "string"},
    },
    "required": [
        "results",
        "code",
        "query",
        "semantic_requested",
        "semantic_source",
        "semantic_profile_id",
        "semantic_collection_name",
        "semantic_fallback_status",
        "semantic_readiness",
        "message",
    ],
    "additionalProperties": False,
    "if": {"properties": {"code": {"const": "semantic_not_ready"}}},
    "then": {
        "properties": {"semantic_fallback_status": {"const": "refused_not_ready"}},
        "required": ["remediation"],
        "not": {"required": ["details"]},
    },
    "else": {
        "properties": {"semantic_fallback_status": {"const": "failed_runtime"}},
        "not": {"required": ["remediation"]},
    },
}
_CONFLICTING_SCOPE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": "Conflicting scope"},
        "code": {"const": "conflicting_path_and_repository"},
        "path": {"type": "string"},
        "paths": {"type": "array", "items": {"type": "string"}},
        "repository": {"type": "string"},
        "hint": {"type": "string"},
    },
    "required": ["error", "code", "hint"],
    "additionalProperties": True,
}
_SUMMARIZATION_UNAVAILABLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": "Summarization not available"},
        "details": {"type": "string"},
    },
    "required": ["error", "details"],
    "additionalProperties": True,
}
_SUMMARY_COUNTERS = (
    "decision_attempts",
    "decision_targets",
    "generation_calls",
    "generation_targets",
    "generated_targets",
    "reused_targets",
    "local_targets",
)
_SUMMARY_WORK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **{
            key: {"type": "integer", "minimum": 0}
            for key in (*_SUMMARY_COUNTERS, "summaries_committed")
        },
        "fallback_reasons": {
            "type": "object",
            "additionalProperties": {"type": "integer", "minimum": 0},
        },
    },
    "required": [*_SUMMARY_COUNTERS, "fallback_reasons"],
    "additionalProperties": False,
}
#: Persistent summary writers refuse while a staged rebuild runs, or report a
#: rebuild that began mid-run (Consiliency/Code-Index-MCP#145).
_REBUILD_IN_PROGRESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": "Rebuild in progress"},
        "code": {"const": "rebuild_in_progress"},
        "tool": {"type": "string"},
        "mutation_performed": {"type": "boolean"},
        "readiness": {"type": ["object", "null"]},
        "message": {"type": "string"},
        "remediation": {"type": ["string", "array", "object", "null"]},
        "retryable": {"type": "boolean"},
        "summaries_committed": {"type": "integer"},
        "summary_work": _SUMMARY_WORK_SCHEMA,
        "chunks_summarized": {"type": "integer"},
        "files": {"type": "array"},
        "total_chunks": {"type": "integer"},
        "note": {"type": "string"},
    },
    "required": ["error", "code", "tool", "mutation_performed", "message"],
    "additionalProperties": True,
}
#: Another writer held the repository writer lock while no rebuild ran; the
#: summary write is retryable (#145).
_WRITER_BUSY_SCHEMA: dict[str, Any] = {
    **_REBUILD_IN_PROGRESS_SCHEMA,
    "properties": {
        **_REBUILD_IN_PROGRESS_SCHEMA["properties"],
        "error": {"const": "Index writer busy"},
        "code": {"const": "writer_busy"},
    },
}
_SQLITE_NOT_INITIALIZED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": "sqlite_store not initialized"},
    },
    "required": ["error"],
    "additionalProperties": True,
}


def _tool_annotations(
    *,
    read_only: bool,
    destructive: bool,
    idempotent: bool,
    open_world: bool,
) -> types.ToolAnnotations:
    return types.ToolAnnotations(
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=open_world,
    )


def _object_schema(
    properties: dict[str, Any],
    *,
    required: Sequence[str] = (),
    additional_properties: bool = False,
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": additional_properties,
    }


_REINDEX_FAILURE_EFFECT = {
    "cause": {"const": "partial_index_failure"},
    "hint": {"const": REINDEX_RECOVERY_HINT},
    "mutation_performed": {"const": True},
    "generation_published": {"const": False},
}
#: Files at or below the path that their plugin could not parse (#208).
_REINDEX_UNPARSED = {
    "incomplete_file_count": {"type": "integer", "minimum": 1},
    "note": {"type": "string"},
}
_REINDEX_CANCELLED_FAILED = [REINDEX_CANCELLED_NEEDS_REBUILD, REINDEX_CANCELLED_INDEX_KEPT]
_REINDEX_OWNER_CHANGED_EFFECT = {
    "cause": {"const": "repository_owner_changed"},
    "hint": {"const": REINDEX_OWNER_CHANGED_HINT},
    "mutation_performed": {"const": True},
    "generation_published": {"const": False},
    "registry_failure_recorded": {"const": False},
    "failed_database_retained": {"type": "boolean"},
    "failed_history_recorded": {"type": "boolean"},
}
_REINDEX_RETAINED_GENERATION = [
    {"properties": {"failed_database_retained": {"const": True}}},
    {"properties": {"failed_history_recorded": {"const": True}}},
]
_REINDEX_OWNER_OBSERVATIONS = {
    key: value
    for key, value in _REINDEX_OWNER_CHANGED_EFFECT.items()
    if key not in _REINDEX_FAILURE_EFFECT
}
_REINDEX_HANDSHAKE_DENIAL_SCHEMA = _object_schema(
    {
        **_HANDSHAKE_REQUIRED_SCHEMA["properties"],
        "mutation_performed": {"const": False},
        "indexed_files": {"type": "integer", "const": 0},
        "durable_files": {"type": "integer", "const": 0},
    },
    required=_HANDSHAKE_REQUIRED_SCHEMA["required"],
)
_REINDEX_CONFLICT_SCHEMA = _object_schema(
    {
        field: _CONFLICTING_SCOPE_SCHEMA["properties"][field]
        for field in ("error", "code", "path", "repository", "hint")
    },
    required=("error", "code", "path", "repository", "hint"),
)
_REINDEX_RESOLUTION_TRANSITION_SCHEMA = _object_schema(
    {
        **{
            field: _INDEX_UNAVAILABLE_SCHEMA["properties"][field]
            for field in ("error", "code", "safe_fallback", "message", "remediation")
        },
        "readiness": {"const": {"ready": False}},
        "tool": {"const": "reindex"},
        "mutation_performed": {"const": False},
    },
    required=(*_INDEX_UNAVAILABLE_SCHEMA["required"], "remediation", "mutation_performed"),
)
_REINDEX_READINESS_REFUSAL_SCHEMA = _object_schema(
    {
        **{
            field: _SECONDARY_READINESS_REFUSAL_SCHEMA["properties"][field]
            for field in ("readiness", "message", "remediation")
        },
        "code": {
            "enum": [
                state.value
                for state in RepositoryReadinessState
                if state != RepositoryReadinessState.READY
            ]
        },
        "results": {"const": []},
        "tool": {"const": "reindex"},
        "mutation_performed": {"const": False},
    },
    required=(
        *_SECONDARY_READINESS_REFUSAL_SCHEMA["required"],
        "mutation_performed",
        "remediation",
    ),
)


def _sample_file_schema() -> dict[str, Any]:
    summary = _object_schema(
        {
            "symbol": {"type": "string"},
            "lines": {"type": "string"},
            "summary": {"type": "string"},
        },
        required=("symbol", "lines", "summary"),
    )
    completed = {
        "file_path": {"type": "string"},
        "chunk_count": {"type": "integer"},
        "chunks_attempted": {"type": "integer"},
        "summaries_written": {"type": "integer"},
        "authoritative_chunks": {"type": "integer"},
        "missing_chunk_ids": {"type": "array", "items": {"type": "string"}},
        "remaining_chunks": {"type": "integer"},
        "scope_drained": {"type": "boolean"},
        "blocked_call_reason": {"type": ["string", "null"]},
        "summaries": {"type": "array", "items": summary},
    }
    return {
        "oneOf": [
            _object_schema(
                {
                    **completed,
                    "summary_work": _SUMMARY_WORK_SCHEMA,
                    "local_descriptions": {
                        "type": "array",
                        "items": _object_schema(
                            {
                                "chunk_id": {"type": "string"},
                                "description": {"type": "string"},
                                "origin": {"const": "local_syntax"},
                                "template_revision": {"type": "string"},
                            },
                            required=("chunk_id", "description", "origin", "template_revision"),
                        ),
                    },
                },
                required=tuple(completed),
            ),
            _object_schema(
                {
                    "file_path": {"type": "string"},
                    "error": {"enum": ["Could not read file", "Could not summarize file"]},
                },
                required=("file_path", "error"),
            ),
        ]
    }


def _search_error_schema() -> dict[str, Any]:
    """Keep all search-specific errors at the established TOOLS branch 5."""
    return {
        "type": "object",
        "oneOf": [
            _object_schema(
                {
                    "error": {
                        "enum": [
                            "Search timeout",
                            "Search failed",
                            "Invalid query",
                            "Invalid friction categories",
                            "Invalid search source filters",
                            "Invalid source type",
                        ]
                    },
                    "details": {"type": "string"},
                    "allowed_categories": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "suggestion": {"type": "string"},
                },
                required=("error", "details"),
            ),
            *(
                _object_schema(
                    {
                        "code": {"const": code},
                        "error": {"const": label},
                        "message": {"type": "string"},
                    },
                    required=("error", "code", "message"),
                )
                for code, label in SEARCH_ERROR_LABELS.items()
            ),
        ],
    }


def _tool(
    *,
    name: str,
    title: str,
    description: str,
    input_schema: dict[str, Any],
    annotations: types.ToolAnnotations,
    output_schema: dict[str, Any],
) -> types.Tool:
    if name != "handshake":
        output_schema = {
            "oneOf": [
                *output_schema["oneOf"],
                _object_schema(
                    {
                        "error": {"const": "MCP server initialization failed"},
                        "details": {"type": "string"},
                        "suggestion": {"type": "string"},
                    },
                    required=("error", "details", "suggestion"),
                ),
                _object_schema(
                    {
                        "error": {"const": f"Tool execution failed: {name}"},
                        "details": {"type": "string"},
                        "tool": {"const": name},
                    },
                    required=("error", "details", "tool"),
                ),
                _object_schema(
                    {
                        "error": {"const": "No response generated"},
                        "tool": {"const": name},
                        "elapsed": {"type": "number"},
                    },
                    required=("error", "tool", "elapsed"),
                ),
            ]
        }
    return types.Tool(
        name=name,
        title=title,
        description=description,
        input_schema=input_schema,
        annotations=annotations,
        # The MCP schema requires an object-typed outputSchema, and the mcp 2.x
        # SDK validates tools/list against it. Every branch of these schemas is
        # already an object, so the top-level "type" does not change what
        # validates (Consiliency/Code-Index-MCP#124).
        output_schema={"type": "object", **output_schema},
        execution=(
            types.ToolExecution(task_support="optional")
            if name in {"reindex", "write_summaries"}
            else None
        ),
    )


def _structured_payload_from_legacy_text(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, list):
        return {"results": payload}
    return {"message": str(payload)}


def _payload_is_error(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("error") is not None:
        return True
    code = payload.get("code")
    if code in {
        "handshake_required",
        "index_unavailable",
        "path_outside_allowed_roots",
        "conflicting_path_and_repository",
        "semantic_not_ready",
        "semantic_search_failed",
        "reindex_failed",
    }:
        return True
    readiness = payload.get("readiness")
    return isinstance(readiness, dict) and readiness.get("ready") is False and bool(code)


def _to_call_tool_result(
    response: Sequence[types.TextContent | types.ImageContent | types.EmbeddedResource],
) -> types.CallToolResult:
    structured_payload: dict[str, Any] | None = None
    if response and isinstance(response[0], types.TextContent):
        try:
            parsed_payload = json.loads(response[0].text)
        except json.JSONDecodeError:
            parsed_payload = {"message": response[0].text}
        structured_payload = _structured_payload_from_legacy_text(parsed_payload)

    return types.CallToolResult(
        content=list(response),
        structured_content=structured_payload,
        is_error=_payload_is_error(structured_payload),
    )


def _build_tool_list() -> list[types.Tool]:
    return [
        _tool(
            name="symbol_lookup",
            title="Symbol Lookup",
            description="Look up a class, function, method, or variable definition from the index when repository readiness is ready. If the tool returns index_unavailable with safe_fallback=native_search, use native search and follow the readiness remediation, such as reindex. Ready misses return not_found with readiness metadata. Accepts optional repository param (registered repo name or filesystem path); filesystem paths must be inside MCP_ALLOWED_ROOTS or the tool returns path_outside_allowed_roots. Answers leave out files outside MCP_ALLOWED_ROOTS, if it is set.",
            input_schema=_object_schema(
                {
                    "symbol": {"type": "string", "description": "The symbol name to look up"},
                    "repository": {
                        "type": "string",
                        "description": _REPOSITORY_DESCRIPTION,
                    },
                },
                required=("symbol",),
            ),
            annotations=_tool_annotations(
                read_only=True,
                destructive=False,
                idempotent=True,
                open_world=False,
            ),
            output_schema={
                "oneOf": [
                    _MISSING_PARAMETER_SCHEMA,
                    _HANDSHAKE_REQUIRED_SCHEMA,
                    _PATH_OUTSIDE_ALLOWED_ROOTS_SCHEMA,
                    _INDEX_UNAVAILABLE_SCHEMA,
                    _object_schema(
                        {
                            "symbol": {"type": "string"},
                            "kind": {"type": ["string", "null"]},
                            "language": {"type": ["string", "null"]},
                            "signature": {"type": ["string", "null"]},
                            "doc": {"type": ["string", "null"]},
                            "defined_in": {"type": "string"},
                            "line": {"type": ["integer", "null"]},
                            "span": {"type": ["object", "array", "null"]},
                            "_usage_hint": {"type": "string"},
                        },
                        required=("symbol", "defined_in"),
                        additional_properties=True,
                    ),
                    _object_schema(
                        {
                            "result": {"const": "not_found"},
                            "symbol": {"type": "string"},
                            "message": {"type": "string"},
                            "readiness": {"type": "object"},
                            "index_issues": {"type": "array"},
                            "suggestion": {"type": "string"},
                        },
                        required=("result", "symbol", "message"),
                        additional_properties=True,
                    ),
                ]
            },
        ),
        _tool(
            name="search_code",
            title="Search Code",
            description=(
                "Search indexed code by literal terms or natural language (semantic=true) "
                "when repository readiness is ready. If the tool returns index_unavailable "
                "with safe_fallback=native_search, use native search and follow the readiness "
                "remediation, such as reindex. Ready misses return results=[] with readiness "
                "metadata. The optional repository selector accepts a registered name or a path "
                "inside MCP_ALLOWED_ROOTS; other paths return path_outside_allowed_roots. "
                "Answers leave out files outside MCP_ALLOWED_ROOTS, if it is set. "
                "Semantic search can send the query to a configured "
                "embedding provider. With an active summary writer and store, search hits can "
                "queue up to five chunks. Search warmup drains these entries without provider "
                "calls or writes. Optional role ranking in commercial shadow mode can send "
                "the query, relative paths and selected code snippets to TypeSafe AI. "
                "Choose semantic or fuzzy per call. Setting both returns semantic_mode_conflict. "
                "Fuzzy search does not support source filters. SimpleDispatcher supports "
                "only unfiltered lexical search."
            ),
            input_schema=_object_schema(
                {
                    "query": {"type": "string", "description": "The search query"},
                    "role": {
                        "type": "string",
                        "enum": list(ROLES),
                        "description": "Prefer definitions, calls, tests or configuration in lexical search.",
                    },
                    "repository": {
                        "type": "string",
                        "description": _REPOSITORY_DESCRIPTION,
                    },
                    "semantic": {
                        "type": "boolean",
                        "description": "Whether to use semantic search",
                        "default": False,
                    },
                    "fuzzy": {
                        "type": "boolean",
                        "description": "Trigram-based fuzzy match for misspelled queries",
                        "default": False,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results",
                        "default": 20,
                    },
                    "source_type": {
                        "type": "string",
                        "enum": ["friction", "history"],
                        "description": "Filter results to a specific source metadata type",
                    },
                    "friction_categories": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional friction categories: hack, todo, fixme, workaround, wish, extraction_hint",
                    },
                    "history_labels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional history labels to match on history issue documents",
                    },
                    "history_repos": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional owner/repo filters for history issue documents",
                    },
                    "include_source_metadata": {
                        "type": "boolean",
                        "description": "Include source metadata on returned results",
                        "default": False,
                    },
                },
                required=("query",),
            ),
            annotations=_tool_annotations(
                read_only=False,
                destructive=False,
                idempotent=False,
                open_world=True,
            ),
            output_schema={
                "if": {
                    "required": ["code"],
                    "properties": {
                        "code": {"enum": ["semantic_not_ready", "semantic_search_failed"]}
                    },
                },
                "then": _SEMANTIC_REFUSAL_SCHEMA,
                "oneOf": [
                    _MISSING_PARAMETER_SCHEMA,
                    _HANDSHAKE_REQUIRED_SCHEMA,
                    _PATH_OUTSIDE_ALLOWED_ROOTS_SCHEMA,
                    _INDEX_UNAVAILABLE_SCHEMA,
                    _SEMANTIC_REFUSAL_SCHEMA,
                    _search_error_schema(),
                    _object_schema(
                        {
                            "results": {
                                "type": "array",
                                "items": _object_schema(
                                    {
                                        "file": {"type": "string"},
                                        "line": {"type": ["integer", "null"]},
                                        "line_end": {"type": ["integer", "null"]},
                                        "symbol": {"type": ["string", "null"]},
                                        "language": {"type": ["string", "null"]},
                                        "snippet": {"type": ["string", "null"]},
                                        "last_indexed": {"type": ["string", "null"]},
                                        "semantic_source": {"type": ["string", "null"]},
                                        "semantic_profile_id": {"type": ["string", "null"]},
                                        "semantic_collection_name": {"type": ["string", "null"]},
                                        "source_metadata": {"type": ["object", "null"]},
                                        "_usage_hint": {"type": "string"},
                                    },
                                    required=("file",),
                                    additional_properties=True,
                                ),
                            },
                            "query": {"type": "string"},
                            "code": {
                                "type": "string",
                                "not": {
                                    "enum": [
                                        "semantic_not_ready",
                                        "semantic_search_failed",
                                        *SEARCH_ERROR_LABELS,
                                    ]
                                },
                            },
                            "message": {"type": "string"},
                            "readiness": {"type": "object"},
                            "coverage": {"type": "object"},
                            "rerank": {"type": "object"},
                            "indexing_in_progress": {"type": "boolean"},
                            "note": {"type": "string"},
                            "semantic_requested": {"type": "boolean"},
                            "semantic_source": {"type": "string"},
                            "semantic_profile_id": {"type": ["string", "null"]},
                            "semantic_collection_name": {"type": ["string", "null"]},
                            "semantic_fallback_status": {
                                "type": "string",
                                "not": {"enum": ["refused_not_ready", "failed_runtime"]},
                            },
                            "source_type": {"type": "string"},
                            "friction_categories": {"type": "array"},
                            "history_labels": {"type": "array"},
                            "history_repos": {"type": "array"},
                            "include_source_metadata": {"type": "boolean"},
                        },
                        required=("results",),
                    ),
                ],
            },
        ),
        _tool(
            name="get_status",
            title="Get Status",
            description=(
                "Get index health, supported languages, and performance statistics. "
                "A cold status check can create local generation or lease state "
                "and contact the configured Qdrant service."
            ),
            input_schema=_object_schema({}),
            annotations=_tool_annotations(
                read_only=False,
                destructive=False,
                idempotent=False,
                open_world=True,
            ),
            output_schema={
                "oneOf": [
                    _HANDSHAKE_REQUIRED_SCHEMA,
                    _object_schema(
                        {
                            "status": {"type": "string"},
                            "version": {"type": "string"},
                            "features": {"type": "object"},
                            "languages": {"type": "object"},
                            "plugins": {"type": "object"},
                            "performance": {"type": "object"},
                            "operations": {"type": "object"},
                            "health": {"type": "object"},
                            "summarization": {"type": "object"},
                            "repositories": {"type": "array"},
                            "grammars": {"type": "object"},
                            "client": {"type": ["object", "null"]},
                        },
                        required=("status", "version", "features", "plugins", "repositories"),
                        additional_properties=True,
                    ),
                ]
            },
        ),
        _tool(
            name="list_plugins",
            title="List Plugins",
            description=(
                "List all loaded plugins and machine-readable plugin availability facts, "
                "including enabled, unsupported, disabled, missing-extra, load-error, "
                "specific-plugin versus registry-only coverage, and default activation posture."
            ),
            input_schema=_object_schema({}),
            annotations=_tool_annotations(
                read_only=True,
                destructive=False,
                idempotent=True,
                open_world=False,
            ),
            output_schema={
                "oneOf": [
                    _HANDSHAKE_REQUIRED_SCHEMA,
                    _object_schema(
                        {
                            "plugin_manager_plugins": {"type": "array"},
                            "supported_languages": {"type": "array"},
                            "loaded_plugins": {"type": "array"},
                            "plugin_availability": {"type": "array"},
                            "availability_counts": {"type": "object"},
                        },
                        required=(
                            "plugin_manager_plugins",
                            "supported_languages",
                            "loaded_plugins",
                            "plugin_availability",
                            "availability_counts",
                        ),
                        additional_properties=True,
                    ),
                ]
            },
        ),
        _tool(
            name="reindex",
            title="Reindex Repository",
            description=(
                "Reindex files in the codebase. A synchronous whole-repository reindex can "
                "build and publish an index when readiness indicates a recoverable state, "
                "including a missing index. Scoped reindex requires a ready repository. Ineligible requests "
                "can return a structured readiness refusal without mutation. "
                "Updates the index for changed files or specific paths. The path must be inside "
                "MCP_ALLOWED_ROOTS or the tool returns path_outside_allowed_roots. It can replace "
                "existing derived index data and contact configured embedding and Qdrant services."
            ),
            input_schema=_object_schema(
                {
                    "path": {
                        "type": "string",
                        "description": "Optional path to reindex. If not provided, reindexes all files.",
                    },
                    "repository": {
                        "type": "string",
                        "description": _REPOSITORY_DESCRIPTION,
                    },
                },
            ),
            annotations=_tool_annotations(
                read_only=False,
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            output_schema={
                "oneOf": [
                    _REINDEX_HANDSHAKE_DENIAL_SCHEMA,
                    {**_PATH_OUTSIDE_ALLOWED_ROOTS_SCHEMA, "additionalProperties": False},
                    _REINDEX_RESOLUTION_TRANSITION_SCHEMA,
                    _REINDEX_READINESS_REFUSAL_SCHEMA,
                    _REINDEX_CONFLICT_SCHEMA,
                    _object_schema(
                        {
                            "error": {"const": "Path not found"},
                            "path": {"type": "string"},
                        },
                        required=("error", "path"),
                    ),
                    _object_schema(
                        {
                            "error": {"const": "Reindex path is outside the selected repository"},
                            "code": {"const": "path_outside_selected_repository"},
                            "repository_id": {"type": "string"},
                            "path": {"type": "string"},
                            "mutation_performed": {"const": False},
                        },
                        required=("error", "code", "repository_id", "path", "mutation_performed"),
                    ),
                    _object_schema(
                        {
                            "path": {"type": "string"},
                            "mode": {"const": "staged_full"},
                            "indexed_files": {"type": "integer"},
                            "mutation_performed": {"const": True},
                            "commit": {"type": ["string", "null"]},
                            "recovery": {"type": ["object", "null"]},
                            "semantic": {"type": ["object", "null"]},
                        },
                        required=("path", "mode", "indexed_files", "mutation_performed", "commit"),
                    ),
                    _object_schema(
                        {
                            "error": {"const": "Full repository rebuild required"},
                            "code": {"const": "full_rebuild_required"},
                            "readiness": {"type": "object"},
                            "mutation_performed": {"const": False},
                            "hint": {"type": "string"},
                        },
                        required=("error", "code", "readiness", "mutation_performed"),
                    ),
                    _object_schema(
                        {
                            "error": {
                                "const": "Whole-repository rebuild does not support task mode"
                            },
                            "code": {"const": "task_scope_unsupported"},
                            "mutation_performed": {"const": False},
                            "hint": {"type": "string"},
                        },
                        required=("error", "code", "mutation_performed"),
                    ),
                    _object_schema(
                        {
                            "path": {"type": "string"},
                            "mode": {"const": "file"},
                            "indexed_files": {"type": "integer", "minimum": 0},
                            "durable_files": {"type": ["integer", "null"]},
                            "mutation_performed": {"type": "boolean"},
                            "message": {"type": "string"},
                            "error": {"type": ["string", "null"]},
                            "cancelled": {"const": False},
                            **_REINDEX_UNPARSED,
                        },
                        required=(
                            "path",
                            "mode",
                            "indexed_files",
                            "mutation_performed",
                            "message",
                        ),
                    ),
                    _object_schema(
                        {
                            "error": {"const": "Reindex failed"},
                            "code": {"type": "string"},
                            "details": {
                                "enum": [
                                    "The scoped update failed and the index requires a full rebuild.",
                                    "The staged repository rebuild did not publish an index.",
                                    "The staged repository rebuild did not publish an index. "
                                    + NO_INDEX_IN_SERVICE,
                                    *(
                                        f"{failed} {kept}"
                                        for failed in (
                                            "The scoped update failed.",
                                            "The staged repository rebuild did not publish an index.",
                                        )
                                        for kept in (INDEX_KEPT_IN_SERVICE, INDEX_KEPT_NOT_CURRENT)
                                    ),
                                ]
                            },
                            "readiness": {"type": ["object", "null"]},
                            **_REINDEX_FAILURE_EFFECT,
                        },
                        required=("error", "code", "details", *_REINDEX_FAILURE_EFFECT),
                    ),
                    _object_schema(
                        {
                            "error": {"const": "Reindex failed"},
                            "code": {"type": "string"},
                            "path": {"type": "string"},
                            "message": {"type": "string"},
                            "details": {"type": ["string", "null"]},
                            "mutation_performed": {"const": False},
                            "readiness": {"type": ["object", "null"]},
                        },
                        required=(
                            "error",
                            "code",
                            "mutation_performed",
                        ),
                    ),
                    {
                        **_object_schema(
                            {
                                "path": {"type": "string"},
                                "mode": {"enum": ["merge", "file"]},
                                "mutation_performed": {"type": "boolean"},
                                "indexed_files": {"type": ["integer", "null"]},
                                "ignored_files": {"type": ["integer", "null"]},
                                "failed_files": {"type": ["integer", "null"]},
                                "total_files": {"type": ["integer", "null"]},
                                "by_language": {"type": ["object", "null"]},
                                "lexical_rows": {"type": ["integer", "null"]},
                                "durable_files": {"type": ["integer", "null"]},
                                "semantic_indexed": {"type": ["integer", "null"]},
                                "semantic_failed": {"type": ["integer", "null"]},
                                "semantic_skipped": {"type": ["integer", "null"]},
                                "semantic_blocked": {"type": ["integer", "null"]},
                                "semantic_stage": {"type": ["string", "null"]},
                                "summaries_written": {"type": ["integer", "null"]},
                                "summary_chunks_attempted": {"type": ["integer", "null"]},
                                "summary_missing_chunks": {"type": ["integer", "null"]},
                                "total_embedding_units": {"type": ["integer", "null"]},
                                "semantic_error": {"type": ["string", "null"]},
                                "semantic_blocker": {
                                    "type": ["object", "null"],
                                    "properties": {
                                        "code": {"type": "string"},
                                        "message": {"type": "string"},
                                        "failing_checks": {
                                            "type": "array",
                                            "items": {"type": "object"},
                                        },
                                        "remediation": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "can_write_semantic_vectors": {"const": False},
                                    },
                                    "required": ["code", "message"],
                                    "additionalProperties": False,
                                },
                                "semantic_paths_queued": {"type": ["integer", "null"]},
                                "semantic_indexer_present": {"type": ["boolean", "null"]},
                                "merge_note": {"type": "string"},
                                **_REINDEX_UNPARSED,
                                "cancelled": {"type": "boolean"},
                                "error": {"type": "null"},
                                "cause": {
                                    "enum": ["partial_index_failure", "repository_owner_changed"]
                                },
                                "hint": {"type": "string"},
                                "generation_published": {"const": False},
                                **_REINDEX_OWNER_OBSERVATIONS,
                            },
                            required=("path", "mode", "mutation_performed", "merge_note"),
                        ),
                        "allOf": [
                            {
                                "if": {
                                    "properties": {"cancelled": {"const": True}},
                                    "required": ["cancelled"],
                                },
                                "then": {
                                    "properties": {
                                        "merge_note": {
                                            "enum": [
                                                REINDEX_CANCELLED_UNPUBLISHED,
                                                REINDEX_CANCELLED_NEEDS_REBUILD,
                                                REINDEX_CANCELLED_INDEX_KEPT,
                                                REINDEX_CANCELLED_PUBLISHED,
                                            ]
                                        },
                                    }
                                },
                                "else": {
                                    "properties": {
                                        "mode": {"const": "merge"},
                                        "mutation_performed": {"const": True},
                                    },
                                },
                            },
                            {
                                "if": {
                                    "anyOf": [
                                        *(
                                            {"required": [key]}
                                            for key in _REINDEX_OWNER_CHANGED_EFFECT
                                            if key != "mutation_performed"
                                        ),
                                        {
                                            "properties": {
                                                "merge_note": {"enum": _REINDEX_CANCELLED_FAILED}
                                            },
                                            "required": ["merge_note"],
                                        },
                                        {
                                            "properties": {
                                                "merge_note": {
                                                    "const": REINDEX_CANCELLED_UNPUBLISHED
                                                },
                                                "mutation_performed": {"const": True},
                                            },
                                            "required": ["merge_note", "mutation_performed"],
                                        },
                                    ],
                                },
                                "then": {
                                    "properties": {"cancelled": {"const": True}},
                                    "required": ["cancelled"],
                                    "oneOf": [
                                        {
                                            "properties": {
                                                **_REINDEX_FAILURE_EFFECT,
                                                "merge_note": {"enum": _REINDEX_CANCELLED_FAILED},
                                            },
                                            "required": list(_REINDEX_FAILURE_EFFECT),
                                            "not": {
                                                "anyOf": [
                                                    {"required": [key]}
                                                    for key in _REINDEX_OWNER_OBSERVATIONS
                                                ],
                                            },
                                        },
                                        {
                                            "properties": {
                                                **_REINDEX_OWNER_CHANGED_EFFECT,
                                                "merge_note": {
                                                    "const": REINDEX_CANCELLED_UNPUBLISHED
                                                },
                                            },
                                            "required": list(_REINDEX_OWNER_CHANGED_EFFECT),
                                            "anyOf": _REINDEX_RETAINED_GENERATION,
                                        },
                                    ],
                                },
                            },
                            {
                                "if": {
                                    "properties": {
                                        "merge_note": {"const": REINDEX_CANCELLED_PUBLISHED}
                                    },
                                },
                                "then": {
                                    "properties": {
                                        "cancelled": {"const": True},
                                        "mutation_performed": {"const": True},
                                    },
                                    "required": ["cancelled"],
                                },
                            },
                        ],
                    },
                    {
                        **_object_schema(
                            {
                                "error": {"const": "Reindex failed"},
                                "code": {"type": "string"},
                                "details": {
                                    "const": "The staged repository rebuild did not publish an index."
                                },
                                "readiness": {"type": ["object", "null"]},
                                **_REINDEX_OWNER_CHANGED_EFFECT,
                            },
                            required=("error", "code", "details", *_REINDEX_OWNER_CHANGED_EFFECT),
                        ),
                        "anyOf": _REINDEX_RETAINED_GENERATION,
                    },
                ],
            },
        ),
        _tool(
            name="write_summaries",
            title="Write Summaries",
            description=(
                "Run the full LLM summarization pass over all un-summarized chunks in the index. "
                "Runs only when repository readiness is ready; non-ready repositories return a "
                "structured readiness refusal without persistence. Sends indexed chunks to "
                "the configured summarization provider and persists results, replacing stale "
                "summaries and invalidating their semantic mappings. Use "
                "summarize_sample first to validate quality. Opt-in summary decisions may send "
                "file source and previous chunks to Typesafe AI, including in shadow mode."
            ),
            input_schema=_object_schema(
                {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of chunks to summarize in this call.",
                        "default": 500,
                    },
                    "repository": {
                        "type": "string",
                        "description": _REPOSITORY_DESCRIPTION,
                    },
                },
            ),
            annotations=_tool_annotations(
                read_only=False,
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            output_schema={
                "oneOf": [
                    _HANDSHAKE_REQUIRED_SCHEMA,
                    _PATH_OUTSIDE_ALLOWED_ROOTS_SCHEMA,
                    _INDEX_UNAVAILABLE_SCHEMA,
                    _SECONDARY_READINESS_REFUSAL_SCHEMA,
                    _REBUILD_IN_PROGRESS_SCHEMA,
                    _WRITER_BUSY_SCHEMA,
                    _SUMMARIZATION_UNAVAILABLE_SCHEMA,
                    _SQLITE_NOT_INITIALIZED_SCHEMA,
                    _object_schema(
                        {
                            "chunks_summarized": {"type": "integer"},
                            "limit": {"type": "integer"},
                            "model_used": {"type": ["string", "null"]},
                            "persisted": {"type": "boolean"},
                            "cancelled": {"const": True},
                            "semantic_vectors_written": {"type": "boolean"},
                            "summary_chunks_attempted": {"type": "integer"},
                            "summary_work": _SUMMARY_WORK_SCHEMA,
                            "summary_missing_chunks": {"type": "integer"},
                        },
                        required=(
                            "chunks_summarized",
                            "limit",
                            "persisted",
                            "semantic_vectors_written",
                            "summary_chunks_attempted",
                            "summary_missing_chunks",
                        ),
                        additional_properties=True,
                    ),
                ]
            },
        ),
        _tool(
            name="summarize_sample",
            title="Summarize Sample",
            description=(
                "Summarize a sample of indexed files using the LLM and return results "
                "for quality evaluation only when repository readiness is ready; non-ready "
                "repositories return a structured readiness refusal without persistence. "
                "Sends sample content to the configured summarization provider. "
                "Opt-in decisions may also send source and prior code to Typesafe AI in shadow or "
                "enforce mode. Local descriptions are preview-only. Set persist=true to store summaries. "
                "Each entry in paths is checked against the sandbox; mismatches return path_outside_allowed_roots."
            ),
            input_schema=_object_schema(
                {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Specific file paths to summarize (optional).",
                    },
                    "n": {
                        "type": "integer",
                        "description": "Number of random files to sample when paths not given.",
                        "default": 3,
                    },
                    "persist": {
                        "type": "boolean",
                        "description": "Save generated summaries to the index, including per-chunk recovery.",
                        "default": False,
                    },
                    "repository": {
                        "type": "string",
                        "description": _REPOSITORY_DESCRIPTION,
                    },
                },
            ),
            annotations=_tool_annotations(
                read_only=False,
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            output_schema={
                "oneOf": [
                    _HANDSHAKE_REQUIRED_SCHEMA,
                    _PATH_OUTSIDE_ALLOWED_ROOTS_SCHEMA,
                    _INDEX_UNAVAILABLE_SCHEMA,
                    _SECONDARY_READINESS_REFUSAL_SCHEMA,
                    _CONFLICTING_SCOPE_SCHEMA,
                    _REBUILD_IN_PROGRESS_SCHEMA,
                    _WRITER_BUSY_SCHEMA,
                    _SUMMARIZATION_UNAVAILABLE_SCHEMA,
                    _SQLITE_NOT_INITIALIZED_SCHEMA,
                    _object_schema(
                        {
                            "files_processed": {"type": "integer"},
                            "total_chunks": {"type": "integer"},
                            "model_used": {"type": ["string", "null"]},
                            "persisted": {"type": "boolean"},
                            "files": {
                                "type": "array",
                                "items": _sample_file_schema(),
                            },
                        },
                        required=("files_processed", "total_chunks", "persisted", "files"),
                        additional_properties=True,
                    ),
                ]
            },
        ),
        _tool(
            name="handshake",
            title="Authenticate Session",
            description=(
                "Authenticate the local STDIO session with the configured "
                "MCP_CLIENT_SECRET guard. Required before other tools when "
                "that local STDIO guard is enabled."
            ),
            input_schema=_object_schema(
                {"secret": {"type": "string"}},
                required=("secret",),
            ),
            annotations=_tool_annotations(
                read_only=False,
                destructive=False,
                idempotent=False,
                open_world=False,
            ),
            output_schema={
                "oneOf": [
                    _MISSING_PARAMETER_SCHEMA,
                    _object_schema(
                        {
                            "authenticated": {"const": True},
                        },
                        required=("authenticated",),
                        additional_properties=True,
                    ),
                    _HANDSHAKE_REQUIRED_SCHEMA,
                ]
            },
        ),
    ]


_shutdown_called = False
_shutdown_task: asyncio.Task | None = None


async def _graceful_shutdown(
    multi_watcher: Any,
    ref_poller: Any,
    store_registry: Any,
    exporter: Any,
    dispatcher: Any = None,
    timeout: float = 1.0,
) -> None:
    """Await one cleanup owner; a timeout never abandons a resource owner."""
    global _shutdown_called, _shutdown_task
    failures = []
    critical_failures = []

    def record_failure(name: str, exc: Exception) -> None:
        failures.append(f"{name} ({type(exc).__name__})")
        if name in {"MultiRepositoryWatcher", "RefPoller", "FileWatcher", "IndexWorker"}:
            critical_failures.append(name)
        logger.error("%s cleanup failed (%s)", name, type(exc).__name__)

    async def cleanup() -> None:
        if _lazy_summarizer is not None:
            try:
                await _lazy_summarizer.stop()
            except Exception as exc:
                record_failure("LazySummarizer", exc)
        components = [
            ("MultiRepositoryWatcher", multi_watcher, "stop"),
            ("RefPoller", ref_poller, "stop"),
            ("FileWatcher", _file_watcher, "stop"),
        ]
        for name, component, method in components:
            if component is not None:
                await stop_component(name, getattr(component, method))
        if critical_failures:
            # A failed watcher may still own an index writer. Keep its stores open.
            raise RuntimeError("Owned resource cleanup failed: " + ", ".join(failures))
        for thread in (_indexing_thread, _fts_rebuild_thread):
            if thread is not None and thread.is_alive():
                await stop_component("IndexWorker", thread.join)
        if critical_failures:
            raise RuntimeError("Owned resource cleanup failed: " + ", ".join(failures))
        for name, component, method in [
            ("Dispatcher", dispatcher, "shutdown"),
            ("StoreRegistry", store_registry, "shutdown"),
            ("PrometheusExporter", exporter, "stop"),
        ]:
            if component is not None:
                await stop_component(name, getattr(component, method))
        if failures:
            raise RuntimeError("Owned resource cleanup failed: " + ", ".join(failures))

    async def stop_component(name: str, stop: Callable[[], None]) -> None:
        worker = asyncio.create_task(asyncio.to_thread(stop))
        try:
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout)
            except asyncio.TimeoutError:
                logger.warning(
                    "%s cleanup exceeded %.1fs; awaiting its resource owner", name, timeout
                )
                await worker
            logger.info("%s stopped", name)
        except Exception as exc:
            record_failure(name, exc)

    if not _shutdown_called:
        _shutdown_called = True
        _shutdown_task = asyncio.create_task(cleanup())
    if _shutdown_task is not None:
        with anyio.CancelScope(shield=True):
            await asyncio.shield(_shutdown_task)


def _force_shutdown() -> None:
    """Last resort for an uncooperative worker: fail the entire owning service."""
    # Do not acquire logging locks or write potentially blocked client pipes here.
    try:
        import psutil

        children = psutil.Process().children(recursive=True)
        for child in children:
            try:
                child.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(children, timeout=1)
    finally:
        os._exit(1)


def _start_shutdown_watchdog() -> threading.Timer:
    watchdog = threading.Timer(_SHUTDOWN_GRACE_SECONDS, _force_shutdown)
    watchdog.daemon = True
    watchdog.start()
    return watchdog


_sigterm_received = False


def _runs_as_init() -> bool:
    return os.getpid() == 1


def _limit_exit(seconds: int) -> None:
    """Let the kernel end a stuck exit with SIGALRM.

    Threads stop during finalization, and native exit hooks run after it. An alarm
    covers both.

    Linux discards that alarm for PID 1, which the server is in a container without
    an init process. There a native timer ends the process with status 1 instead,
    unless the exit is stuck in a native exit hook. It writes nothing to stderr,
    because a client that stopped reading would block it.
    """
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(seconds)
    if _runs_as_init():
        # Without a spare descriptor or thread, a healthy exit must still succeed.
        with contextlib.suppress(OSError, RuntimeError):
            discard = os.open(os.devnull, os.O_WRONLY)
            faulthandler.dump_traceback_later(seconds, exit=True, file=discard)


def _sigterm_while_exiting(*_args: Any) -> None:
    """After cleanup, let the exit finish, but bound it: it may be stuck.

    Nothing after this needs a Python handler. One may never run again: a signal
    that lands just before the interpreter blocks joining a thread is only noted.
    """
    _limit_exit(_EXIT_GRACE_SECONDS)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


def _ignore_sigterm_while_finalizing() -> None:
    """Cover the last window, where Python handlers no longer exist (atexit hook).

    Finalization resets every Python-level handler to SIG_DFL but keeps SIG_IGN.
    """
    _limit_exit(_FINALIZE_GRACE_SECONDS)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


def _hold_sigterm(loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> None:
    """Route SIGTERM to ``callback`` without giving the loop ownership of it.

    ``loop.add_signal_handler`` cannot be used: removing the handler, or closing
    the loop, restores the default action while the process is still alive.
    """

    global _sigterm_received
    _sigterm_received = False

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        global _sigterm_received
        _sigterm_received = True
        try:
            loop.call_soon_threadsafe(callback)
        except RuntimeError:  # The loop closed before cleanup could take over.
            _sigterm_while_exiting()

    signal.signal(signal.SIGTERM, _on_sigterm)
    # Restart interrupted system calls, as add_signal_handler does.
    signal.siginterrupt(signal.SIGTERM, False)
    atexit.register(_ignore_sigterm_while_finalizing)


#: Verdict for a malformed line that is a response: drop it, never answer it.
_DROP_LINE: Any = object()


def _malformed_line_reply(line: str) -> dict[str, Any] | Any | None:
    """JSON-RPC error for a line the SDK would drop, or ``None`` to pass it on.

    The mcp 2.x STDIO transport discards a line that is not a valid JSON-RPC
    message without answering, so a client waiting on that id hangs. JSON-RPC
    2.0 says to reply: -32700 (Parse error) for invalid JSON and -32600
    (Invalid Request) for JSON that is not a request, with ``id`` null when it
    cannot be determined (#132 review N3).

    A malformed *response* (an object with ``result`` or ``error`` and no
    ``method``) returns :data:`_DROP_LINE` instead. Responses are never
    answered, and its ``id`` belongs to the server's own request-id space, so
    echoing it could make the client fail an unrelated call of its own with the
    same id (#132 re-check R2).
    """
    try:
        types.jsonrpc_message_adapter.validate_json(line, by_name=False)
        return None
    except ValueError, RecursionError:
        pass
    try:
        payload = json.loads(line)
    except ValueError, RecursionError:
        error = {"code": types.PARSE_ERROR, "message": "Parse error"}
        request_id: Any = None
    else:
        if (
            isinstance(payload, dict)
            and ("result" in payload or "error" in payload)
            and "method" not in payload
        ):
            return _DROP_LINE
        error = {"code": types.INVALID_REQUEST, "message": "Invalid Request"}
        request_id = payload.get("id") if isinstance(payload, dict) else None
        if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
            request_id = None
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


async def _stdio_input(
    reader: asyncio.StreamReader,
    on_eof: Callable[[], None],
    output: "_StdioOutput | None" = None,
) -> AsyncIterator[str]:
    while True:
        line = await reader.readline()
        if not line:
            on_eof()
            return
        text = line.decode("utf-8", errors="replace")
        if output is not None:
            if not text.strip():
                continue
            reply = _malformed_line_reply(text)
            if reply is _DROP_LINE:
                logger.debug(
                    "Dropped a malformed JSON-RPC response (%d bytes); responses are not answered",
                    len(line),
                )
                continue
            if reply is not None:
                logger.warning(
                    "Rejected a malformed JSON-RPC line (%d bytes) with error %d",
                    len(line),
                    reply["error"]["code"],
                )
                await output.write(json.dumps(reply) + "\n")
                continue
        yield text


class _StdioOutput:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer

    async def write(self, value: str) -> None:
        self.writer.write(value.encode("utf-8"))
        await self.writer.drain()

    async def flush(self) -> None:
        await self.writer.drain()


# ---------------------------------------------------------------------------
# Module-level initialize_services() — hoisted from _serve()'s lazy_initialize()
# ---------------------------------------------------------------------------


def _log_grammar_availability() -> None:
    """Warn loudly at startup when registry grammars cannot load offline.

    Files in those languages are never indexed without chunks: staged
    rebuilds leave the languages out and publish the rest with degraded
    coverage (#117); other index paths fail them (``grammar_unavailable``).
    ``get_status`` reports the same state (#116 review S3).
    """
    try:
        from mcp_server.utils import grammar_cache

        status = grammar_cache.grammar_status()
    except Exception as exc:  # noqa: BLE001 - never block startup on the check
        logger.warning("Tree-sitter grammar check failed: %s", type(exc).__name__)
        return
    if status["state"] == "ready":
        return
    logger.error(
        "Tree-sitter grammars unavailable offline for %d language(s) (%s)%s. "
        "Staged rebuilds leave those languages out (coverage degraded); other "
        "index paths fail their files until fixed. %s",
        len(status["languages"]),
        ", ".join(status["languages"]) or "none",
        (
            "; unsafe libs dir: " + "; ".join(status["libs_dir_problems"])
            if status["libs_dir_problems"]
            else ""
        ),
        status["remediation"],
    )


async def initialize_services() -> None:
    """Initialize all services needed for the MCP server."""
    global dispatcher, plugin_manager, sqlite_store, initialization_error
    global _file_watcher, _indexing_thread, _fts_rebuild_thread
    global _indexing_total_files, _indexing_started_at, _local_ctx
    _auto_index = False

    _log_grammar_availability()

    try:
        from mcp_server.config.settings import resolve_inference_policy
        from mcp_server.core.ignore_patterns import build_walker_filter

        policy = resolve_inference_policy()
        current_dir = Path.cwd()
        enable_multi_path = os.getenv("MCP_ENABLE_MULTI_PATH", "true").lower() == "true"

        logger.info("Searching for index using multi-path discovery...")
        discovery = IndexDiscovery(current_dir, enable_multi_path=enable_multi_path)
        index_info = discovery.get_index_info()

        if not index_info["enabled"]:
            if os.getenv("MCP_INDEX_ENABLED", "").lower() == "false":
                raise RuntimeError("MCP indexing disabled via MCP_INDEX_ENABLED=false")
            explicit_config = discovery.get_index_config()
            if explicit_config is not None and explicit_config.get("enabled") is False:
                raise RuntimeError("MCP indexing disabled in .mcp-index.json")
            logger.info("No MCP index config found — will auto-initialize index on first use")

        index_path = discovery.get_local_index_path()

        if index_path:
            logger.info(f"Found index at: {index_path}")
            sqlite_store = SQLiteStore(str(index_path))

            validation_result = validate_index(sqlite_store, current_dir)
            if not validation_result["valid"]:
                for issue in validation_result["issues"]:
                    logger.warning(f"  - {issue}")

            _vstats = validation_result.get("stats", {})
            if _vstats.get("bm25_documents", 1) == 0 and _vstats.get("total_files", 0) > 0:
                _heal_store = sqlite_store

                def _rebuild_fts():
                    try:
                        rows = _heal_store.rebuild_fts_code()
                        logger.info(f"BM25 FTS rebuild complete: {rows} documents")
                    except Exception as _fts_err:
                        logger.warning(
                            f"BM25 FTS rebuild failed (non-fatal): {type(_fts_err).__name__}"
                        )

                _fts_rebuild_thread = threading.Thread(
                    target=_rebuild_fts, daemon=True, name="mcp-fts-rebuild"
                )
                _fts_rebuild_thread.start()
        else:
            index_dir = current_dir / ".mcp-index"
            index_dir.mkdir(exist_ok=True)
            keep_out_of_git(index_dir)
            index_path = index_dir / "code_index.db"
            logger.info(f"No index found — creating new index at {index_path}")
            sqlite_store = SQLiteStore(str(index_path))
            _auto_index = True

        # Initialize dispatcher (simple or enhanced with plugins)
        if USE_SIMPLE_DISPATCHER:
            logger.info("Using SimpleDispatcher (BM25-only mode)")
            dispatcher = SimpleDispatcher()
        else:
            logger.info("Initializing plugin system...")
            config_path = Path("plugins.yaml")
            plugin_manager = PluginManager(sqlite_store=sqlite_store)

            logger.info(f"Loading plugins (timeout: {PLUGIN_LOAD_TIMEOUT}s)...")
            try:
                with timeout(PLUGIN_LOAD_TIMEOUT):
                    load_result = plugin_manager.load_plugins_safe(
                        config_path if config_path.exists() else None
                    )
                    if not load_result.success:
                        logger.error(f"Plugin loading failed: {load_result.error.message}")
                    else:
                        logger.info(f"Plugin loading completed: {load_result.metadata}")
            except TimeoutError:
                logger.warning(f"Plugin loading timed out after {PLUGIN_LOAD_TIMEOUT} seconds")

            active_plugins = plugin_manager.get_active_plugins() if plugin_manager else {}
            plugin_instances = list(active_plugins.values())
            logger.info(f"Loaded {len(plugin_instances)} active plugins from plugin manager")

            logger.info("Creating enhanced dispatcher with timeout protection...")
            semantic_registry = None
            try:
                if policy.semantic_search_enabled and getattr(_repo_resolver, "_registry", None):
                    from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry

                    semantic_registry = SemanticIndexerRegistry(_repo_resolver._registry)
            except Exception as _sem_reg_err:
                logger.warning("Semantic registry unavailable: %s", type(_sem_reg_err).__name__)
            dispatcher = EnhancedDispatcher(
                plugins=plugin_instances,
                enable_advanced_features=True,
                use_plugin_factory=True,
                lazy_load=True,
                semantic_search_enabled=policy.semantic_search_enabled,
                memory_aware=True,
                multi_repo_enabled=None,
                reranker_type=policy.reranker_type or "none",
                semantic_indexer_registry=semantic_registry,
            )

        _supported = dispatcher.supported_languages
        supported_languages = _supported() if callable(_supported) else _supported
        logger.info(f"Enhanced dispatcher created - supports {len(supported_languages)} languages")

        # Build a minimal RepoContext for local single-repo use when no registry is available
        if sqlite_store is not None and _local_ctx is None:
            try:
                from datetime import datetime as _dt

                from mcp_server.core.repo_context import RepoContext
                from mcp_server.storage.multi_repo_manager import RepositoryInfo
                from mcp_server.storage.repo_identity import (
                    _run_git,
                    compute_repo_id,
                    resolve_tracked_branch,
                )

                _repo_id_result = compute_repo_id(current_dir)
                _repo_id = (
                    _repo_id_result.repo_id
                    if hasattr(_repo_id_result, "repo_id")
                    else str(_repo_id_result)
                )
                _git_common_dir = getattr(_repo_id_result, "git_common_dir", None)
                _current_commit = _run_git(["rev-parse", "HEAD"], current_dir)
                _current_branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], current_dir)
                _tracked_branch = resolve_tracked_branch(_git_common_dir)
                _reg_entry = RepositoryInfo(
                    repository_id=_repo_id,
                    name=current_dir.name,
                    path=current_dir,
                    index_path=Path(sqlite_store.db_path),
                    language_stats={},
                    total_files=0,
                    total_symbols=0,
                    indexed_at=_dt.now(),
                    current_commit=_current_commit,
                    current_branch=_current_branch,
                    tracked_branch=_tracked_branch,
                    git_common_dir=(str(_git_common_dir) if _git_common_dir else None),
                )
                _local_ctx = RepoContext(
                    repo_id=_repo_id,
                    sqlite_store=sqlite_store,
                    workspace_root=current_dir,
                    tracked_branch=_tracked_branch,
                    registry_entry=_reg_entry,
                )
            except Exception as _ctx_err:
                logger.debug(
                    f"Could not build local RepoContext (non-fatal): {type(_ctx_err).__name__}"
                )

        if (
            policy.semantic_search_enabled
            and isinstance(dispatcher, EnhancedDispatcher)
            and not (
                getattr(dispatcher, "_semantic_registry", None)
                or getattr(dispatcher, "_semantic_indexer_fallback", None)
            )
        ):
            logger.warning(
                "Semantic search not available — running in BM25-only mode. "
                "Set VOYAGE_API_KEY (Voyage AI) or configure a vLLM endpoint in "
                "code-index-mcp.profiles.yaml to enable semantic (vector) search."
            )

        # Start FileWatcher — deferred until after auto-index when _auto_index is True
        if _file_watcher is None and isinstance(dispatcher, EnhancedDispatcher):
            try:
                _file_watcher = FileWatcher(
                    root=current_dir,
                    dispatcher=dispatcher,
                    ctx=_local_ctx,
                    index_manager=_git_index_manager,
                )
                if not _auto_index:
                    _file_watcher.start()
                    logger.info(f"FileWatcher started, watching {current_dir}")
                # else: started inside _run_initial_index() after indexing completes
            except Exception as _fw_err:
                logger.warning(f"FileWatcher failed to start (non-fatal): {type(_fw_err).__name__}")

        # Guard: skip auto-index for very large repos
        if _auto_index:
            _max_files = int(os.getenv("MCP_AUTO_INDEX_MAX_FILES", "100000"))
            _file_count = 0
            _is_excluded = build_walker_filter(current_dir)
            for _root, _dirs, _files in os.walk(current_dir, followlinks=False):
                _dirs[:] = [d for d in _dirs if not _is_excluded(Path(_root) / d)]
                _file_count += len(_files)
                if _file_count > _max_files:
                    break
            if _file_count > _max_files:
                logger.warning(f"Repository has >{_max_files} files — skipping auto-index")
                _auto_index = False

        if (
            _auto_index
            and _indexing_thread is None
            and isinstance(dispatcher, EnhancedDispatcher)
            and os.getenv("MCP_AUTO_INDEX", "true").lower() != "false"
        ):
            _captured_dir = current_dir
            _captured_store = sqlite_store

            _captured_ctx = _local_ctx

            def _run_initial_index():
                logger.info("Background initial index started...")
                try:
                    if _captured_ctx is not None:
                        stats = dispatcher.index_directory(
                            _captured_ctx, _captured_dir, recursive=True
                        )
                    else:
                        # Fallback: walk files and index without ctx (BM25 only via sqlite_store)
                        stats = {"indexed_files": 0}
                        if _captured_store is not None:
                            for _f in _captured_dir.rglob("*.py"):
                                try:
                                    _content = _f.read_text(encoding="utf-8")
                                    _hash = (
                                        __import__("hashlib").sha256(_content.encode()).hexdigest()
                                    )
                                    _fid = _captured_store.store_file(
                                        "local",
                                        str(_f),
                                        str(_f.relative_to(_captured_dir)),
                                        language="python",
                                        size=len(_content),
                                        hash=_hash,
                                    )
                                    if _fid:
                                        _captured_store.store_code_chunk(
                                            _fid, _content, 1, _content.count("\n") + 1
                                        )
                                        stats["indexed_files"] += 1
                                except Exception:
                                    pass
                    if _captured_store:
                        _captured_store.rebuild_fts_code()
                    if (
                        _captured_ctx is not None
                        and _captured_ctx.registry_entry.current_commit
                        and int(stats.get("failed_files", stats.get("failed", 0)) or 0) == 0
                    ):
                        _captured_ctx.registry_entry.last_indexed_commit = (
                            _captured_ctx.registry_entry.current_commit
                        )
                        _captured_ctx.registry_entry.last_indexed_branch = (
                            _captured_ctx.registry_entry.current_branch
                        )
                        _captured_ctx.registry_entry.last_indexed = _dt.now()
                    logger.info(f"Background initial index complete: {stats}")
                except Exception as _idx_err:
                    logger.error(f"Background initial index failed: {type(_idx_err).__name__}")
                finally:
                    if _file_watcher is not None:
                        try:
                            _file_watcher.start()
                            logger.info(
                                f"FileWatcher started after initial index, watching {_captured_dir}"
                            )
                        except Exception as _fw_err:
                            logger.warning(
                                f"FileWatcher failed to start (non-fatal): {type(_fw_err).__name__}"
                            )

            _indexing_total_files = _file_count
            _indexing_started_at = time.time()
            _indexing_thread = threading.Thread(
                target=_run_initial_index, daemon=True, name="mcp-initial-index"
            )
            _indexing_thread.start()
            logger.info(f"Indexing {_captured_dir} in background")

    except Exception as e:
        logger.error(f"Failed to initialize services: {type(e).__name__}")
        initialization_error = str(e)


# ---------------------------------------------------------------------------
# Module-level call_tool() — hoisted from _serve()'s closure
# ---------------------------------------------------------------------------

# Per-process singleton gate and lazy summarizer (scoped to process lifetime)
_gate: Optional[HandshakeGate] = None
_lazy_summarizer: Optional[Any] = None
_init_lock: Optional[asyncio.Lock] = None


class _UnknownToolError(MCPError):
    """A dispatch-owned error for a name outside the static catalog."""

    def __init__(self) -> None:
        super().__init__(
            types.INVALID_PARAMS, "Unknown tool", {"available_tools": list(_PUBLIC_TOOL_NAMES)}
        )


def _check_tool_authentication(name: str, arguments: dict) -> types.CallToolResult | None:
    global _gate
    if _gate is None:
        _gate = HandshakeGate()
        if not _gate.enabled:
            logger.warning("running unauthenticated — MCP_CLIENT_SECRET not set")
    denial = _gate.check(name, arguments)
    if denial is None:
        return None
    return _to_call_tool_result(tool_handlers._json_text_response(denial))


async def call_tool(
    name: str,
    arguments: dict | None,
    *,
    session: Any = None,
    task_request: TaskRequest | None = None,
) -> types.CallToolResult | types.CreateTaskResult:
    """Dispatch one MCP tool call.

    ``session`` is the request's ``ServerSession`` and ``task_request`` its task
    view; both are ``None`` when called outside an MCP request (tests, shims).
    The mcp 2.x SDK passes them to ``_on_call_tool`` instead of the v1
    ``request_ctx`` contextvar, which it removed.
    """
    global _lazy_summarizer, _init_lock

    # Authenticate before request-scoped setup or any lazy service side effects.
    gate_error = _check_tool_authentication(name, arguments or {})
    if gate_error is not None:
        return gate_error
    if name not in _PUBLIC_TOOL_NAMES:
        raise _UnknownToolError()

    tool_def = next(tool for tool in _build_tool_list() if tool.name == name)
    if task_request is not None:
        task_request.validate_for_tool(tool_def)

    if name == "handshake":
        logger.info("=== MCP Tool Call: handshake args=%s ===", {"secret": "[REDACTED]"})
        start_time = time.time()
        secret = (arguments or {}).get("secret", "")
        payload: dict[str, Any]
        if (
            _gate is not None
            and isinstance(secret, str)
            and secret.isascii()
            and _gate.verify(secret)
        ):
            payload = {"authenticated": True}
            tool_status = "success"
        else:
            payload = {"error": "Invalid secret.", "code": "handshake_required"}
            tool_status = "error"
        record_tool_call(name, tool_status)
        logger.info("=== MCP Tool Response: handshake (%.2fs) ===", time.time() - start_time)
        return _to_call_tool_result(
            [types.TextContent(type="text", text=tool_handlers._ensure_response(payload))]
        )

    _current_session = session
    _request_experimental = task_request
    _client_name = None
    try:
        _params = getattr(_current_session, "client_params", None)
        _client_name = getattr(getattr(_params, "client_info", None), "name", None)
    except Exception as _e:
        logger.debug("client info not available: %s", type(_e).__name__)

    # Lazy initialize on first call
    if dispatcher is None and sqlite_store is None and initialization_error is None:
        if _init_lock is None:
            _init_lock = asyncio.Lock()
        async with _init_lock:
            if dispatcher is None and sqlite_store is None and initialization_error is None:
                await initialize_services()

    if initialization_error:
        return _to_call_tool_result(
            [
                types.TextContent(
                    type="text",
                    text=tool_handlers._ensure_response(
                        {
                            "error": "MCP server initialization failed",
                            "details": "The server could not initialize index services.",
                            "suggestion": (
                                "No index found. Run 'mcp-index index' or "
                                "'python scripts/reindex_current_repo.py' in your repository root."
                            ),
                        }
                    ),
                )
            ]
        )

    from mcp_server.config.settings import Settings, learned_models_allowed

    if _lazy_summarizer is None and sqlite_store is not None and learned_models_allowed():
        from mcp_server.indexing.summarization import LazyChunkWriter

        _settings = Settings.from_environment()
        profile_id = _settings.get_semantic_default_profile()
        _lazy_summarizer = LazyChunkWriter(
            db_path=sqlite_store.db_path,
            qdrant_client=None,
            session=_current_session,
            client_name=_client_name,
            summarization_config={
                **_settings.get_profile_summarization_config(profile_id),
                "profile_id": profile_id,
            },
        )
        _lazy_summarizer.start()
    elif _lazy_summarizer is not None and _current_session is not None:
        _lazy_summarizer.update_session(_current_session)

    log_name = name
    logger.info("MCP tool call: %s", log_name)
    start_time = time.time()

    _effective_resolver = (
        _repo_resolver
        if _repo_resolver is not None
        else (_LocalRepoResolver() if _local_ctx is not None else None)
    )
    common_kwargs = dict(
        arguments=arguments or {},
        dispatcher=dispatcher,
        repo_resolver=_effective_resolver,
    )

    _tool_status = "success"
    try:
        if name == "symbol_lookup":
            response = await tool_handlers.handle_symbol_lookup(
                **common_kwargs,
                sqlite_store=sqlite_store,
            )
        elif name == "search_code":
            response = await tool_handlers.handle_search_code(
                **common_kwargs,
                sqlite_store=sqlite_store,
                indexing_thread=_indexing_thread,
                lazy_summarizer=_lazy_summarizer,
            )
        elif name == "get_status":
            response = await tool_handlers.handle_get_status(
                **common_kwargs,
                sqlite_store=sqlite_store,
                file_watcher=_file_watcher,
                indexing_thread=_indexing_thread,
                indexing_started_at=_indexing_started_at,
                indexing_total_files=_indexing_total_files,
                lazy_summarizer=_lazy_summarizer,
                server_version=_SERVER_VERSION,
                use_simple_dispatcher=USE_SIMPLE_DISPATCHER,
                current_session=_current_session,
                client_name=_client_name,
            )
        elif name == "list_plugins":
            response = await tool_handlers.handle_list_plugins(
                **common_kwargs,
                plugin_manager=plugin_manager,
            )
        elif name == "reindex":
            response = await tool_handlers.handle_reindex(
                **common_kwargs,
                sqlite_store=sqlite_store,
                request_experimental=_request_experimental,
                task_registry=_task_registry,
                git_index_manager=_git_index_manager,
            )
        elif name == "write_summaries":
            response = await tool_handlers.handle_write_summaries(
                **common_kwargs,
                sqlite_store=sqlite_store,
                lazy_summarizer=_lazy_summarizer,
                current_session=_current_session,
                client_name=_client_name,
                request_experimental=_request_experimental,
                task_registry=_task_registry,
            )
        elif name == "summarize_sample":
            response = await tool_handlers.handle_summarize_sample(
                **common_kwargs,
                sqlite_store=sqlite_store,
                lazy_summarizer=_lazy_summarizer,
                current_session=_current_session,
                client_name=_client_name,
            )
    except _UnknownToolError, SafeTaskProtocolError:
        raise
    except Exception as e:
        _tool_status = "error"
        if isinstance(e, MCPError) and isinstance(e.__cause__, TaskCapacityError):
            record_tool_call(log_name, _tool_status)
            return _tool_error_result(str(e.__cause__))
        logger.error("MCP tool execution failed (%s)", type(e).__name__)
        response = tool_handlers._tool_execution_failure(name)

    record_tool_call(log_name, _tool_status)

    elapsed = time.time() - start_time
    logger.info("MCP tool response: %s (%.2fs)", log_name, elapsed)

    if isinstance(response, types.CreateTaskResult):
        return response

    if not response:
        response = [
            types.TextContent(
                type="text",
                text=tool_handlers._ensure_response(
                    {
                        "error": "No response generated",
                        "tool": name,
                        "elapsed": elapsed,
                    }
                ),
            )
        ]

    return _to_call_tool_result(response)


def _tool_error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)],
        is_error=True,
    )


async def _on_list_tools(
    ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
) -> types.ListToolsResult:
    return types.ListToolsResult(tools=_build_tool_list())


def _make_call_tool_handler(task_runtime: TaskRuntime | None):
    """Build the ``tools/call`` handler with the v1 SDK decorator's contract.

    The mcp 1.x ``@server.call_tool()`` decorator validated arguments against
    the tool's ``inputSchema`` and turned any handler exception into an
    ``isError`` result. The 2.x lowlevel server does neither (a raised
    exception becomes a JSON-RPC error), so known tools keep those behaviours
    (Consiliency/Code-Index-MCP#124). Unknown names return an RPC error after auth.
    """

    async def _on_call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        name = params.name
        arguments = params.arguments or {}
        result: types.CallToolResult | types.CreateTaskResult
        try:
            denial = _check_tool_authentication(name, arguments)
            if denial is not None:
                return denial
            if name not in _PUBLIC_TOOL_NAMES:
                raise _UnknownToolError()
            tool = next((tool for tool in _build_tool_list() if tool.name == name), None)
            if tool is not None:
                try:
                    jsonschema.validate(instance=arguments, schema=tool.input_schema)
                except jsonschema.ValidationError as exc:
                    if exc.validator == "required":
                        missing = next(
                            key for key in exc.validator_value if key not in exc.instance
                        )
                        return _tool_error_result(
                            f"Input validation error: {missing!r} is a required property"
                        )
                    field = next(iter(exc.absolute_path), None)
                    target = (
                        field if field in tool.input_schema.get("properties", {}) else "arguments"
                    )
                    return _tool_error_result(
                        f"Input validation error: {target} failed the {exc.validator} rule"
                    )
            task_request = (
                task_runtime.request(ctx, params)
                if task_runtime is not None
                else TaskRequest(None, None, ctx.session)
            )
            result = await call_tool(
                name, arguments, session=ctx.session, task_request=task_request
            )
        except _UnknownToolError, SafeTaskProtocolError:
            raise
        except Exception as exc:
            logger.error("MCP tool request failed (%s)", type(exc).__name__)
            return _tool_error_result("Tool execution failed")
        if isinstance(result, types.CreateTaskResult):
            raise TaskCreated(result)
        return result

    return _on_call_tool


# ---------------------------------------------------------------------------
# _serve() — thin orchestrator
# ---------------------------------------------------------------------------


def _build_server(task_runtime: TaskRuntime | None = None) -> Server[Any]:
    """Construct the lowlevel MCP server with its handlers.

    ``version`` is the index-it-mcp package version, which the ``initialize``
    reply reports as ``serverInfo.version`` (Consiliency/Code-Index-MCP#128).
    """
    server: Server[Any] = Server(
        _SERVER_NAME,
        version=__version__,
        instructions=_SERVER_INSTRUCTIONS,
        on_list_tools=_on_list_tools,
        on_call_tool=_make_call_tool_handler(task_runtime),
    )
    if task_runtime is not None:
        task_runtime.authorize = lambda method: _check_tool_authentication(method, {}) is None
        task_runtime.install(server)
    return server


def _initialization_options(server: Server[Any]) -> Any:
    """Advertise the project's Tasks compatibility on handshake-era connections.

    The pinned SDK maps all four handshake revisions to the November 2025
    methods model. The SDK derives July 2026 discovery capabilities without
    Tasks.
    """
    options = server.create_initialization_options(experimental_capabilities={})
    if server.get_request_handler("tasks/get") is not None:
        options.capabilities.tasks = tasks_capability()
    return options


def _startup_witness() -> dict[str, Any]:
    """Capture interpreter identity and applied limits for private smoke probes."""
    from importlib.metadata import version

    import mcp
    import mcp_types
    import psutil

    import mcp_server
    from mcp_server.plugins.memory_aware_manager import get_memory_aware_manager

    manager = get_memory_aware_manager()
    return {
        "pid": os.getpid(),
        "executable": str(Path(sys.executable).resolve()),
        "prefix": str(Path(sys.prefix).resolve()),
        "python": list(sys.version_info[:3]),
        "modules": {
            key: str(Path(module.__file__).resolve())
            for key, module in {"project": mcp_server, "sdk": mcp, "types": mcp_types}.items()
        },
        "versions": {name: version(name) for name in ("index-it-mcp", "mcp", "mcp-types")},
        "workers": manager.max_workers,
        "memory_bytes": manager.max_memory_bytes,
        "rss_bytes": psutil.Process().memory_info().rss,
    }


async def _serve(registry_path=None, *, owns_process: bool = False) -> None:
    """Set up and run the MCP stdio server.

    ``owns_process`` is for the standalone CLI only: SIGTERM then stays handled
    until the process exits. For embedded callers it returns to the default action.
    """
    from mcp_server.core.logging import configure_private_diagnostics

    configure_private_diagnostics()
    global _shutdown_called, _gate, _repo_resolver, _store_registry, _task_registry
    global _git_index_manager, dispatcher

    _shutdown_called = False
    lock_registry.allow_waits()

    from mcp_server.config.environment import load_local_env_files

    load_local_env_files()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(__import__("sys").stderr)],
    )

    logger.info("=" * 60)
    logger.info("Code Index MCP Server Starting")
    logger.info(
        f"Dispatcher Mode: {'Simple (BM25-only)' if USE_SIMPLE_DISPATCHER else 'Enhanced (with plugins)'}"
    )
    logger.info(f"Plugin Timeout: {PLUGIN_LOAD_TIMEOUT} seconds")
    logger.info("=" * 60)
    from mcp_server.artifacts.attestation import warn_if_gh_attestation_missing

    warn_if_gh_attestation_missing()

    # Process-wide service pool — stateless, no cwd capture
    store_registry, repo_resolver, _disp, repo_registry, git_index_manager = (
        initialize_stateless_services(registry_path=registry_path)
    )
    _repo_resolver = repo_resolver
    _store_registry = store_registry
    _git_index_manager = git_index_manager
    dispatcher = _disp

    # Start Prometheus metrics exporter
    exporter: PrometheusExporter = get_prometheus_exporter()
    if os.getenv("MCP_METRICS_PORT"):
        exporter.start(int(os.environ["MCP_METRICS_PORT"]))

    # Start multi-repo watcher + ref poller eagerly, after registries are ready
    multi_watcher: Optional[MultiRepositoryWatcher] = None
    ref_poller: Optional[RefPoller] = None
    try:
        from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher as _ED

        if isinstance(_disp, _ED):
            multi_watcher = MultiRepositoryWatcher(
                registry=repo_registry,
                dispatcher=_disp,
                index_manager=git_index_manager,
                repo_resolver=repo_resolver,
            )
            ref_poller = RefPoller(
                registry=repo_registry,
                git_index_manager=git_index_manager,
                dispatcher=_disp,
                repo_resolver=repo_resolver,
            )
            multi_watcher.start_watching_all()
            ref_poller.start()
            logger.info("MultiRepositoryWatcher and RefPoller started")
    except Exception as _watcher_err:
        from mcp_server.core.lifecycle import retirement_watchdog

        with retirement_watchdog():
            cleanup_errors = []
            for owner, stop in ((ref_poller, "stop"), (multi_watcher, "stop_watching_all")):
                if owner is not None:
                    try:
                        getattr(owner, stop)()
                    except Exception as cleanup_error:
                        cleanup_errors.append(cleanup_error)
            if cleanup_errors:
                raise RuntimeError("Watcher startup cleanup failed") from cleanup_errors[0]
        multi_watcher = None
        ref_poller = None
        logger.warning("MultiRepositoryWatcher failed to start (%s)", type(_watcher_err).__name__)

    # Install SIGTERM/SIGINT handlers for graceful shutdown
    _loop = asyncio.get_running_loop()
    serve_scope = anyio.CancelScope()
    watchdog: threading.Timer | None = None

    def _handle_signal() -> None:
        nonlocal watchdog
        if watchdog is None:
            logger.info("Transport stopping; shutting down owned resources")
            watchdog = _start_shutdown_watchdog()
            # An in-flight reindex runs in a worker thread that the serve scope
            # cannot cancel (abandon_on_cancel=False): without this it kept
            # building, published, and left cleanup too little of the grace
            # window, so the watchdog force-exited a healthy service
            # (#116 review S1).
            request_shutdown = getattr(git_index_manager, "request_shutdown", None)
            if callable(request_shutdown):
                request_shutdown()
            # A writer still waiting for another process's rebuild cannot see
            # that request: it would outlast the grace window the same way.
            lock_registry.cancel_waits()
        serve_scope.cancel()

    hold_sigterm = owns_process and os.name == "posix"
    try:
        if hold_sigterm:
            _hold_sigterm(_loop, _handle_signal)
        else:
            _loop.add_signal_handler(signal.SIGTERM, _handle_signal)
        _loop.add_signal_handler(signal.SIGINT, _handle_signal)
    except NotImplementedError:
        pass

    # Fresh gate for this server invocation
    _gate = HandshakeGate()
    if not _gate.enabled:
        logger.warning("running unauthenticated \u2014 MCP_CLIENT_SECRET not set")

    _task_registry = MCPTaskRegistry()
    task_runtime = TaskRuntime(_task_registry)
    server = _build_server(task_runtime)

    transports = []
    try:
        with serve_scope:
            transport_options: dict[str, Any] = {}
            if os.name == "posix":
                # Cancellable pipes avoid an uninterruptible SDK readline worker
                # when a client keeps stdin open after sending a termination signal.
                reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
                transport, _ = await _loop.connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
                )
                transports.append(transport)
                transport, protocol = await _loop.connect_write_pipe(
                    lambda: asyncio.streams.FlowControlMixin(loop=_loop), sys.stdout.buffer
                )
                transports.append(transport)
                writer = asyncio.StreamWriter(transport, protocol, None, _loop)
                stdout = _StdioOutput(writer)
                transport_options = {
                    "stdin": _stdio_input(reader, _handle_signal, stdout),
                    "stdout": stdout,
                }
            async with stdio_server(**transport_options) as (read_stream, write_stream):
                async with task_runtime.running():
                    if os.environ.get("MCP_PROTOCOL_STARTUP_WITNESS") == "1":
                        print(
                            "MCP_PROTOCOL_STARTUP " + json.dumps(_startup_witness()),
                            file=sys.stderr,
                            flush=True,
                        )
                    await server.run(
                        read_stream,
                        write_stream,
                        _initialization_options(server),
                        raise_exceptions=False,
                    )
    finally:
        _handle_signal()
        cleanup_succeeded = False
        try:
            await _graceful_shutdown(
                multi_watcher,
                ref_poller,
                store_registry,
                exporter,
                dispatcher=_disp,
            )
            cleanup_succeeded = True
        finally:
            for transport in transports:
                transport.close()
            await _loop.shutdown_default_executor()
            if cleanup_succeeded:
                # Nothing of this server waits any more; an embedding process may.
                lock_registry.allow_waits()
            if cleanup_succeeded and watchdog is not None:
                watchdog.cancel()
            if hold_sigterm:
                signal.signal(signal.SIGTERM, _sigterm_while_exiting)
                if _sigterm_received:
                    _sigterm_while_exiting()
            for sig in (signal.SIGINT,) if hold_sigterm else (signal.SIGTERM, signal.SIGINT):
                try:
                    _loop.remove_signal_handler(sig)
                except NotImplementedError:
                    pass


def run(*, owns_process: bool = False) -> None:
    """Boot the MCP stdio server.

    Pass ``owns_process=True`` only when the process exits after this returns.
    """
    asyncio.run(_serve(owns_process=owns_process))


async def main() -> None:
    """Async entry point — used by the shim for asyncio.run(main())."""
    await _serve()


if __name__ == "__main__":
    run(owns_process=True)
